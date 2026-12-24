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

Set OCI_REGION=ap-mumbai-1, SHAPE=VM.Standard.A1.Flex,
SHAPE_CONFIGS=2:12,1:6, BOOT_VOLUME_GB=150 and DISPLAY_NAME as desired.

For Telegram notifications set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
SMTP variables are optional; Telegram and email are independent.

## Runtime behaviour

The worker launches the existing one-shot script in a four-minute retry window,
then waits one minute before starting another cycle. The OCI script continues
to check for an existing non-terminated instance before attempting a launch.
Run exactly one Coolify replica to avoid concurrent launch attempts.

## Important current-code limitations

The OCI launcher currently auto-selects the first availability domain and
selects a public subnet with a public IP. This deployment package does not
silently change those network semantics. If private networking is required,
configure a private subnet with NAT egress and update/test the OCI VNIC selection
before enabling the worker.

The current SSH_PUBLIC_KEY setting is supplied externally. This deployment
does not yet generate and rotate a fresh SSH key pair per successful new VM.
Keep the matching private key secure and backed up.

## Migration safety

Do not disable the existing GitHub Actions workflow until the Coolify container
has been tested and confirmed to be the only active launcher. Do not run the
GitHub workflow and Coolify worker concurrently: both can attempt instance
creation.
