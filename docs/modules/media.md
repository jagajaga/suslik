# Module `media`: encrypted attachments

Photos, voice notes and files from your chats do not go into the vault (they would be
synced to every device and readable by anything that reads the vault). They go into an
**rclone crypt** store; notes carry signed links that the `media-proxy` decrypts on request.

```
./install module add media
./install doctor media
```

## What the installer creates

In `DATA_DIR/media/`:

| File | What |
|---|---|
| `store/` | the encrypted files (names and contents) |
| `config/rclone.conf` | the crypt remote `mediacrypt:` with the two keys in rclone's obscured form |
| `config/hmac.secret` | signs the links in your notes |
| `config/KEY-BACKUP.txt` | the two keys in clear text, to copy away |

## Do this now: back up the keys

Without the two keys the store cannot be read by anyone, including you.

1. Copy `DATA_DIR/media/config/KEY-BACKUP.txt` into a password manager.
2. Delete the file from the server. `./install doctor media` complains until you do.

## Test a restore

`./install doctor media` writes a random file through the crypt remote, reads it back,
compares it, and checks that the bytes on disk are not the plain ones. To test the backup of
the keys themselves, on another machine:

```
rclone config create mediacrypt crypt remote=/path/to/a/copy/of/store \
    password=<password from the backup> password2=<password2 from the backup>
rclone ls mediacrypt:
```

## Object storage instead of the local disk

A server set up with a bucket (the setup page's Backups choice, or the apps' Settings ▸ Backups before any media was
stored) keeps the store in that bucket under `media/`: `MEDIA_STORE_REMOTE=suslik-media-s3:<bucket>/media`, its S3
remote in `config/rclone.conf`, and `[mediacrypt]` made over it with fresh keys. Without one, the store is
`DATA_DIR/media/store` on the server's disk.

By hand: add your bucket as an rclone remote in `DATA_DIR/media/config/rclone.conf`, then change the
`remote =` line of `[mediacrypt]` to `yourremote:bucket/path`. The keys stay the same, so
existing files can be moved with `rclone copy`. The provider sees ciphertext and sizes only.

## Checked by the install test (`E2E_FULL=1`)

Store provisioning and the encrypted round trip; the auth proxy routing `/secure/media` to
the media proxy once the module is added (without a password prompt: the link carries its
own signature). The Telegram and WhatsApp checks then fetch real files through their signed
links, byte for byte, and get a 404 for a wrong signature. Not checked: an object-storage
remote, a browser or Obsidian showing the media.
