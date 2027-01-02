"""
OCI Always Free A1 "sniper".

Keeps trying to launch a VM.Standard.A1.Flex instance until Oracle has capacity,
then emails you the details. Designed to run from GitHub Actions on a cron, but
works the same on any Linux box.

SAFE FOR PUBLIC REPOS: GitHub Actions logs of a public repo are public, so this
script never prints OCIDs, IPs, emails or names of your resources. Everything
it logs goes through redact(), and the sensitive details are sent only by email.

All configuration comes from environment variables (see README.md).
"""

import json
import os
import random
import re
import smtplib
import sys
import time
from email.message import EmailMessage

import oci

IN_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"

# --------------------------------------------------------------------------- #
# Redaction - nothing identifying may reach the (public) log
# --------------------------------------------------------------------------- #

_REDACT_PATTERNS = [
    (re.compile(r"ocid1\.[A-Za-z0-9._-]+"), "ocid1.***"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "x.x.x.x"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "***@***"),
    (re.compile(r"\b[A-Za-z0-9]{4}:[A-Z]{2}-[A-Z]+-\d-(AD-\d)\b"), r"****:\1"),
    (re.compile(r"(?:[0-9a-f]{2}:){15}[0-9a-f]{2}", re.I), "**:**"),
    (re.compile(r"-----BEGIN[\s\S]*?-----END[^-]*-----"), "[private key]"),
    (re.compile(r"https?://\S+"), "[url]"),  # SDK errors embed OCIDs in URLs
]


def redact(text):
    text = str(text)
    for pattern, repl in _REDACT_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def mask(value):
    """Ask GitHub to mask a value we discovered at runtime (belt and braces)."""
    if IN_GITHUB and value:
        print(f"::add-mask::{value}", flush=True)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {redact(msg)}", flush=True)


def fail(msg):
    log(f"ERROR: {msg}")
    sys.exit(1)


def describe_error(err):
    """Short, safe description of an OCI ServiceError (its str() leaks OCIDs)."""
    return redact(f"HTTP {err.status} {err.code}: {err.message}")


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


def env(name, default=None, required=False):
    value = os.environ.get(name, "").strip()
    if not value:
        if required:
            fail(f"Missing required setting: {name}")
        return default
    return value


def parse_shapes(raw):
    """'2:12,2:6' -> [(2.0, 12.0), (1.0, 6.0)]"""
    shapes = []
    try:
        for part in raw.split(","):
            if part.strip():
                ocpus, mem = part.strip().split(":")
                shapes.append((float(ocpus), float(mem)))
    except ValueError:
        fail("SHAPE_CONFIGS must look like '2:12,1:6'")
    if not shapes:
        fail("SHAPE_CONFIGS is empty")
    return shapes


TENANCY = env("OCI_TENANCY_OCID", required=True)
OCI_CONFIG = {
    "user": env("OCI_USER_OCID", required=True),
    "tenancy": TENANCY,
    "fingerprint": env("OCI_FINGERPRINT", required=True),
    "key_content": env("OCI_PRIVATE_KEY", required=True),
    "region": env("OCI_REGION", "ap-mumbai-1"),
}
if env("OCI_KEY_PASSPHRASE"):
    OCI_CONFIG["pass_phrase"] = env("OCI_KEY_PASSPHRASE")

COMPARTMENT = env("OCI_COMPARTMENT_OCID", TENANCY)
SSH_PUBLIC_KEY = env("SSH_PUBLIC_KEY", required=True)
if "PRIVATE KEY" in SSH_PUBLIC_KEY or not SSH_PUBLIC_KEY.startswith(("ssh-", "ecdsa-")):
    fail("SSH_PUBLIC_KEY must be the contents of your .pub file (starts with 'ssh-rsa'). "
         "It looks like a private key was pasted - never use the private key here.")

# Reuse the already-verified hermes-vcn public subnet unless explicitly overridden.
SUBNET_OCID = env("OCI_SUBNET_OCID")
IMAGE_OCID = env("OCI_IMAGE_OCID")                    # auto-detected if empty
AVAILABILITY_DOMAIN = env("OCI_AVAILABILITY_DOMAIN")  # auto-detected if empty

SHAPE = env("SHAPE", "VM.Standard.A1.Flex")
# Tried in order on every attempt: biggest free size first, then smaller ones.
SHAPE_CONFIGS = parse_shapes(env("SHAPE_CONFIGS", "2:12,2:6"))
# Fixed shapes (e.g. VM.Standard.E2.1.Micro) take no size; try them once per attempt.
IS_FLEX = SHAPE.endswith(".Flex")
if not IS_FLEX:
    SHAPE_CONFIGS = [(0, 0)]
BOOT_VOLUME_GB = int(env("BOOT_VOLUME_GB", "150"))
DISPLAY_NAME = env("DISPLAY_NAME", "free-arm-server")

# Hard guardrails: this worker must never drift to a paid shape or configuration.
if SHAPE != "VM.Standard.A1.Flex":
    fail("Only VM.Standard.A1.Flex is permitted; paid/different shapes are disabled.")
if SHAPE_CONFIGS != [(2.0, 12.0), (2.0, 6.0)]:
    fail("Only SHAPE_CONFIGS=2:12,2:6 is permitted, in that priority order.")
if BOOT_VOLUME_GB != 150:
    fail("Only the approved 150 GB boot volume is permitted.")
if OCI_CONFIG["region"] != "us-phoenix-1":
    fail("This deployment is locked to Phoenix (us-phoenix-1).")
OS_NAME = env("OS_NAME", "Canonical Ubuntu")
OS_VERSION = env("OS_VERSION", "24.04")

RETRY_INTERVAL = int(env("RETRY_INTERVAL_SECONDS", "60"))
RUN_MINUTES = float(env("RUN_MINUTES", "25"))  # how long one run keeps trying

SMTP_HOST = env("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(env("SMTP_PORT", "465"))
SMTP_USER = env("SMTP_USER")
SMTP_PASS = env("SMTP_PASS")
EMAIL_TO = env("EMAIL_TO", SMTP_USER)

NO_RETRY = oci.retry.NoneRetryStrategy()
PROGRESS_FILE = env("PROGRESS_FILE", "/data/oracle-sniper-progress.json")


def update_progress(**changes):
    try:
        data = {}
        if os.path.exists(PROGRESS_FILE):
            with open(PROGRESS_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        data.update(changes)
        os.makedirs(os.path.dirname(PROGRESS_FILE) or ".", exist_ok=True)
        temp_path = PROGRESS_FILE + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(temp_path, PROGRESS_FILE)
        return data
    except Exception as exc:
        log(f"Progress tracking update failed: {type(exc).__name__}")
        return {}


def record_launch_attempt(size):
    data = {}
    try:
        if os.path.exists(PROGRESS_FILE):
            with open(PROGRESS_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
    except Exception:
        data = {}
    attempts = int(data.get("attempts", 0)) + 1
    update_progress(attempts=attempts, latest_status=f"Attempt #{attempts}: requesting {size}")
    return attempts


def record_progress_status(status):
    update_progress(latest_status=status, last_update_epoch=int(time.time()))


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def set_github_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{key}={value}\n")


def send_telegram(subject, body):
    token = env("TELEGRAM_BOT_TOKEN")
    chat_id = env("TELEGRAM_CHAT_ID")
    if not (token and chat_id):
        log("Telegram not configured - skipping Telegram notification.")
        return False
    # Send account-specific instance details only to the explicitly configured chat.
    import json
    from urllib.error import HTTPError
    from urllib.parse import urlencode
    from urllib.request import Request, urlopen
    payload = urlencode({"chat_id": chat_id, "text": f"{subject}\n\n{body}"}).encode()
    request = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            if response.status != 200:
                raise RuntimeError(f"Telegram HTTP status {response.status}")
        log("Telegram notification sent.")
        return True
    except Exception as exc:
        # Never print the request URL or token. Telegram's response description
        # is safe to log and distinguishes invalid credentials from chat errors.
        if isinstance(exc, HTTPError):
            try:
                response_data = json.loads(exc.read().decode("utf-8", errors="replace"))
                description = response_data.get("description", "No description returned")
            except Exception:
                description = "Could not read Telegram error response"
            log(f"Telegram notification failed: HTTP {exc.code}: {description}")
        else:
            log(f"Telegram notification failed: {type(exc).__name__}")
        return False


def send_email(subject, body):
    if SMTP_USER and SMTP_PASS and EMAIL_TO:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = SMTP_USER
        msg["To"] = EMAIL_TO
        msg.set_content(body)
        try:
            if SMTP_PORT == 465:
                with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
                    smtp.login(SMTP_USER, SMTP_PASS)
                    smtp.send_message(msg)
            else:
                with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as smtp:
                    smtp.starttls()
                    smtp.login(SMTP_USER, SMTP_PASS)
                    smtp.send_message(msg)
            log("Email sent.")
        except Exception as exc:  # never let notification failure hide a created instance
            log(f"Email failed: {type(exc).__name__}: {exc}")
    else:
        log("Email not configured - skipping email notification.")
    send_telegram(subject, body)


def is_capacity_error(err):
    return "capacity" in f"{err.code} {err.message}".lower()


def find_existing_instance(compute):
    instances = oci.pagination.list_call_get_all_results(
        compute.list_instances, compartment_id=COMPARTMENT, display_name=DISPLAY_NAME
    ).data
    for inst in instances:
        if inst.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return inst
    return None


def pick_availability_domain(identity):
    if AVAILABILITY_DOMAIN:
        return AVAILABILITY_DOMAIN
    ads = identity.list_availability_domains(compartment_id=TENANCY).data
    if not ads:
        fail("No availability domains found - check region / credentials.")
    mask(ads[0].name)
    return ads[0].name


def pick_subnet(network):
    if SUBNET_OCID:
        return SUBNET_OCID
    subnets = oci.pagination.list_call_get_all_results(
        network.list_subnets, compartment_id=COMPARTMENT, lifecycle_state="AVAILABLE"
    ).data
    public = [s for s in subnets if not s.prohibit_public_ip_on_vnic]
    # A public subnet is only reachable if its route table points at an internet gateway.
    usable = [s for s in public if has_internet_route(network, s.route_table_id)]
    if not usable:
        fail("No public subnet with an internet gateway found. In the OCI console: "
             "Networking > Virtual Cloud Networks > Start VCN Wizard > "
             "'Create VCN with Internet Connectivity'.")
    log(f"Internet-connected public subnet found ({len(usable)} available, using the first).")
    return usable[0].id


def has_internet_route(network, route_table_id):
    try:
        rules = network.get_route_table(route_table_id).data.route_rules or []
    except oci.exceptions.ServiceError:
        return False
    return any(r.network_entity_id and r.network_entity_id.startswith("ocid1.internetgateway")
               and r.destination == "0.0.0.0/0" for r in rules)


def pick_image(compute):
    if IMAGE_OCID:
        return IMAGE_OCID
    images = compute.list_images(
        compartment_id=COMPARTMENT,
        operating_system=OS_NAME,
        operating_system_version=OS_VERSION,
        shape=SHAPE,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    preferred = [i for i in images if "minimal" not in i.display_name.lower()
                 and "gpu" not in i.display_name.lower()]
    chosen = (preferred or images or [None])[0]
    if chosen is None:
        fail(f"No image found for {OS_NAME} {OS_VERSION} on {SHAPE}. Set OCI_IMAGE_OCID.")
    log(f"Using image: {chosen.display_name}")  # public Oracle image name, not secret
    return chosen.id


def public_ip_of(compute, network, instance_id):
    atts = compute.list_vnic_attachments(
        compartment_id=COMPARTMENT, instance_id=instance_id
    ).data
    for att in atts:
        if att.lifecycle_state == "ATTACHED":
            vnic = network.get_vnic(att.vnic_id).data
            if vnic.public_ip:
                return vnic.public_ip
    return None


def wait_until_running(compute, instance_id, timeout=600):
    end = time.time() + timeout
    state = None
    while time.time() < end:
        state = compute.get_instance(instance_id).data.lifecycle_state
        if state in ("RUNNING", "TERMINATED", "TERMINATING"):
            return state
        time.sleep(10)
    return state


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #


def run():
    # Check persisted global cooldown before making ANY OCI API request.
    progress = {}
    try:
        with open(PROGRESS_FILE, "r", encoding="utf-8") as fh:
            progress = json.load(fh)
    except (OSError, ValueError, TypeError):
        progress = {}
    now = time.time()
    next_allowed = float(progress.get("next_allowed_epoch", 0) or 0)
    if next_allowed > now:
        remaining = int(next_allowed - now)
        log(f"Global launch cooldown active for another {remaining}s; making no OCI API requests.")
        return

    identity = oci.identity.IdentityClient(OCI_CONFIG, retry_strategy=NO_RETRY)
    compute = oci.core.ComputeClient(OCI_CONFIG, retry_strategy=NO_RETRY)
    network = oci.core.VirtualNetworkClient(OCI_CONFIG, retry_strategy=NO_RETRY)

    # Always Free A1 capacity is only available in the tenancy home region.
    subscriptions = identity.list_region_subscriptions(TENANCY).data
    home_region = next((r.region_name for r in subscriptions if r.is_home_region), None)
    if not home_region:
        fail("Could not verify tenancy home region; refusing to launch.")
    if OCI_CONFIG["region"] != home_region:
        fail(
            f"Configured region {OCI_CONFIG['region']} is not tenancy home region "
            f"{home_region}; refusing launch to protect Always Free-only policy."
        )

    if find_existing_instance(compute):
        log("Instance already exists. Nothing to do.")
        set_github_output("done", "true")
        return

    if not SUBNET_OCID:
        fail("OCI_SUBNET_OCID must point to a subnet in the configured home region.")
    subnet = network.get_subnet(SUBNET_OCID).data
    if subnet.lifecycle_state != "AVAILABLE":
        fail("Configured subnet is not AVAILABLE; refusing launch.")

    ads = identity.list_availability_domains(compartment_id=TENANCY).data
    if not ads:
        fail("No availability domains found - check region / credentials.")
    ad_names = [ad.name for ad in ads]
    for name in ad_names:
        mask(name)

    image_id = pick_image(compute)
    sizes = ", ".join(f"{o:g} OCPU/{m:g} GB" for o, m in SHAPE_CONFIGS) if IS_FLEX else "fixed size"
    log(
        f"Home region {home_region} | {SHAPE} | sizes in priority order: {sizes} | "
        f"Availability domains: {len(ad_names)}"
    )

    last_429 = float(progress.get("last_429_epoch", 0) or 0)
    rate_limit_count = int(progress.get("rate_limit_count", 0) or 0)
    if last_429 and now - last_429 > 86400:
        rate_limit_count = 0

    # One controlled sweep: try the preferred size in every AD, then the
    # fallback size in every AD. Never continue AD rotation after a 429.
    attempt = 0
    limit_errors = 0
    capacity_errors = 0
    rate_limited = False
    last_launch_request = 0.0

    for ocpus, mem in SHAPE_CONFIGS:
        size = f"{ocpus:g} OCPU/{mem:g} GB" if IS_FLEX else "fixed size"
        for ad in ad_names:
            attempt += 1
            # Global pacing across all ADs and both sizes.
            gap = 12 - (time.time() - last_launch_request)
            if gap > 0:
                time.sleep(gap)

            details = oci.core.models.LaunchInstanceDetails(
                compartment_id=COMPARTMENT,
                availability_domain=ad,
                display_name=DISPLAY_NAME,
                shape=SHAPE,
                shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                    ocpus=ocpus, memory_in_gbs=mem
                ) if IS_FLEX else None,
                source_details=oci.core.models.InstanceSourceViaImageDetails(
                    image_id=image_id, boot_volume_size_in_gbs=BOOT_VOLUME_GB
                ),
                create_vnic_details=oci.core.models.CreateVnicDetails(
                    subnet_id=SUBNET_OCID, assign_public_ip=True
                ),
                metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
            )
            record_launch_attempt(f"{size} in {ad}")
            try:
                last_launch_request = time.time()
                inst = compute.launch_instance(details, retry_strategy=NO_RETRY).data
            except oci.exceptions.ServiceError as err:
                if err.status == 429:
                    rate_limit_count += 1
                    # 60s, 120s, 240s ... capped at 15m, plus jitter.
                    base = min(60 * (2 ** min(rate_limit_count - 1, 4)), 900)
                    delay = int(base + random.uniform(5, 35))
                    next_epoch = int(time.time() + delay)
                    update_progress(
                        rate_limit_count=rate_limit_count,
                        last_429_epoch=int(time.time()),
                        next_allowed_epoch=next_epoch,
                        latest_status=f"HTTP 429; global cooldown {delay}s; stopped AD sweep",
                    )
                    log(
                        f"HTTP 429 on {size}; stopped all AD/size requests. "
                        f"Global exponential cooldown: {delay}s."
                    )
                    rate_limited = True
                    break

                if is_capacity_error(err):
                    capacity_errors += 1
                    log(f"{size} in {ad}: out of capacity; moving to next AD.")
                    record_progress_status(f"{size} in {ad}: out of capacity")
                    continue

                if err.code == "LimitExceeded" or "limit" in (err.message or "").lower():
                    limit_errors += 1
                    log(f"{size} in {ad}: OCI limit/quota rejected this configuration.")
                    record_progress_status(f"{size} in {ad}: OCI limit/quota rejected")
                    continue
                raise

            mask(inst.id)
            log(f"Launch accepted with {size} in {ad}! Waiting for RUNNING...")
            record_progress_status(f"Launch accepted with {size} in {ad}; waiting for RUNNING")
            state = wait_until_running(compute, inst.id)
            if state in ("TERMINATED", "TERMINATING"):
                log(f"Instance went to {state} (capacity reclaimed); ending this sweep.")
                return

            ip = public_ip_of(compute, network, inst.id)
            mask(ip)
            ip_text = ip or "(not assigned yet - check the console)"
            log(f"SUCCESS: instance is {state}. Details sent by email (not logged).")
            record_progress_status(f"SUCCESS: instance is {state}")
            update_progress(next_allowed_epoch=0, rate_limit_count=0, last_429_epoch=0)
            send_email(
                "OCI instance created",
                f"Your Oracle Cloud instance is ready.\n\\n"
                f"Name:      {DISPLAY_NAME}\\n"
                f"Shape:     {SHAPE} ({size} RAM)\\n"
                f"Region:    {OCI_CONFIG['region']}\\n"
                f"AD:        {ad}\\n"
                f"State:     {state}\\n"
                f"Public IP: {ip_text}\\n"
                f"OCID:      {inst.id}\\n\\n"
                f"Connect:   ssh -i <your-private-key> ubuntu@{ip_text}\\n"
                f"(Oracle Linux images use the user 'opc' instead of 'ubuntu'.)\\n",
            )
            set_github_output("done", "true")
            return

        if rate_limited:
            break

    if rate_limited:
        return

    if capacity_errors:
        # Capacity is a host-side condition, not a reason to hammer OCI APIs.
        delay = random.randint(600, 1200)
        update_progress(
            next_allowed_epoch=int(time.time() + delay),
            latest_status=f"No capacity in sweep; next attempt after {delay}s",
        )
        log(
            f"Sweep complete: {capacity_errors} capacity response(s), "
            f"{limit_errors} quota response(s). Next sweep in {delay}s."
        )
        return

    if limit_errors:
        log(
            f"Sweep complete: {limit_errors} quota/limit response(s); "
            "no paid fallback will be attempted."
        )
        record_progress_status("OCI quota/limit rejected all tested free configurations")
        send_telegram(
            "OCI Sniper: free quota/limit blocked launch",
            "Oracle rejected the configured Always Free A1 sizes with a quota/limit response. "
            "No paid fallback was attempted. Check OCI quotas and existing A1 usage.",
        )
        return

    log(f"Sweep complete after {attempt} launch request(s); no instance was created.")


def main():
    # Never let a raw traceback reach the log: OCI errors embed OCIDs and URLs.
    try:
        run()
    except oci.exceptions.ServiceError as err:
        if err.status == 429:
            progress = {}
            try:
                with open(PROGRESS_FILE, "r", encoding="utf-8") as fh:
                    progress = json.load(fh)
            except (OSError, ValueError, TypeError):
                progress = {}
            count = int(progress.get("rate_limit_count", 0) or 0) + 1
            last_429 = float(progress.get("last_429_epoch", 0) or 0)
            if last_429 and time.time() - last_429 > 86400:
                count = 1
            base = min(60 * (2 ** min(count - 1, 4)), 900)
            delay = int(base + random.uniform(5, 35))
            update_progress(
                rate_limit_count=count,
                last_429_epoch=int(time.time()),
                next_allowed_epoch=int(time.time() + delay),
                latest_status=f"HTTP 429 from OCI API; global cooldown {delay}s",
            )
            log(f"HTTP 429 from OCI API; no further OCI calls for {delay}s.")
            return
        hint = ""
        if err.status in (401, 404):
            hint = " (check OCI_USER_OCID / OCI_TENANCY_OCID / OCI_FINGERPRINT / OCI_PRIVATE_KEY and policies)"
        fail(describe_error(err) + hint)
    except oci.exceptions.InvalidConfig as err:
        fields = err.args[0] if err.args and isinstance(err.args[0], dict) else {}
        fail(f"Invalid OCI config, check these secrets: {', '.join(fields) or 'unknown'}")
    except Exception as err:
        fail(f"{type(err).__name__}: {err}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--test-telegram"]:
        ok = send_telegram(
            "Oracle Sniper — Telegram test",
            "Telegram notification test successful. This was a test only; no OCI instance launch was attempted.",
        )
        raise SystemExit(0 if ok else 1)
    elif sys.argv[1:]:
        print("Usage: python oracle_sniper.py [--test-telegram]", flush=True)
        raise SystemExit(2)
    else:
        main()
