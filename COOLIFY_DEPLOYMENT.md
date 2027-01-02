# Coolify deployment

## Build settings

- Build pack: Dockerfile
- Dockerfile location: /Dockerfile
- Start command: leave empty (the image CMD starts coolify_worker.py)
- Replicas: exactly 1
- Persistent storage: mount a persistent volume at /data
- Restart policy: unless-stopped (Coolify default is fine)

## Required environment variables

Add these in Coolify as secrets:

- OCI_USER_OCID
- OCI_TENANCY_OCID
- OCI_FINGERPRINT
- OCI_PRIVATE_KEY
- SSH_PUBLIC_KEY

Set OCI_REGION=us-phoenix-1 only if Phoenix is the tenancy home region.
Set OCI_SUBNET_OCID to a subnet OCID in that same region. Set SHAPE=VM.Standard.A1.Flex,
SHAPE_CONFIGS=2:12,2:6, BOOT_VOLUME_GB=150 and DISPLAY_NAME as desired.

The launcher verifies the tenancy home region before launching. It tries
2 OCPU/12 GB in every AD first, then 2 OCPU/6 GB in every AD. It never
changes shape family or attempts paid capacity. The fallback is still subject
to remaining Always Free A1 OCPU, memory and block-volume allowances.

HTTP 429 stops the current sweep and persists a global exponential cooldown
(up to 15 minutes, with jitter) before any further OCI API requests. Capacity
errors are handled separately with a randomized 10–20 minute cooldown.

For Telegram notifications set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
SMTP variables are optional; Telegram and email are independent.

## Runtime behaviour

The worker runs one controlled launch sweep per cycle and waits five minutes
between cycles. The launcher checks for an existing non-terminated instance,
then tries all configured sizes across all availability domains. A 429 stops
the sweep and persists a global exponential cooldown; capacity exhaustion
persists a separate randomized cooldown.
Run exactly one Coolify replica to avoid concurrent launch attempts.

## Important current-code limitations

The launcher rotates through every availability domain returned by OCI.
It requires OCI_SUBNET_OCID and verifies that the subnet is AVAILABLE in the
configured region. The current VNIC configuration still requests a public IP;
if private networking is required, configure and test private-subnet/NAT
VNIC settings before enabling the worker.

The current SSH_PUBLIC_KEY setting is supplied externally. This deployment
does not yet generate and rotate a fresh SSH key pair per successful new VM.
Keep the matching private key secure and backed up.

## Migration safety

Do not disable the existing GitHub Actions workflow until the Coolify container
has been tested and confirmed to be the only active launcher. Do not run the
GitHub workflow and Coolify worker concurrently: both can attempt instance
creation.
