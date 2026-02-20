iOS WhatsApp Photo Extractor

Overview

This program extracts WhatsApp media (photos and videos) from iOS backups and organises them into per‑contact folders. It can also optionally extract the iPhone’s camera roll. It was made and tested in Windows. The tool supports both encrypted and unencrypted iTunes backups: when no passphrase is provided it reads the manifest and copies hashed files directly from the backup. Unencrypted backups contain fewer categories of data but can be extracted more quickly because there is no decryption step. When processing an encrypted backup, the tool can perform a minimal extraction for a single contact, pulling only the database and that contact’s media folder instead of the entire domain. This reduces the time and disk space needed when you only care about one conversation.

Before you run this extractor take a backup of your iPhone and locate the resulting local backup folder.

You can run the .exe file directly (https://github.com/ioswhatsapp/ios-whatsapp-photo-extractor/releases/tag/v1.0.0), just put in the following:
1. Location of backup folder 
2. Encryption key if encrypted backup (unencrypted works much faster)
3. Location for temp folder (gets deleted at the end but can take some space during the extraction process)
4. Output folder location
5. You can dry run without APPLY and YES. For actual run tick those boxes.
6. Input phone number if you wish to get just one contact out. Also good for testing the program.

# Edit and fix as much as you please

Requirements when running with python

Python 3.9 or later

iphone_backup_decrypt
 (installed via pip) — used to decrypt encrypted iOS backups. It is licensed under MIT with a BSD 3‑Clause component.

pyinstaller
 if you wish to build a standalone executable.

An encrypted iTunes backup (for full functionality) or an unencrypted backup. If you do not have a backup password the tool still works in unencrypted mode, but be aware that unencrypted backups omit some data categories and are less secure.

Installation

Clone or download this repository.

Install dependencies:

pip install iphone_backup_decrypt
# Optional: to build a standalone binary
pip install pyinstaller


Building an executable (optional): If you wish to distribute a single binary, you can build one using PyInstaller. A typical command on Windows is:

pyinstaller --onefile --windowed --hidden-import=iphone_backup_decrypt --name WhatsAppAppliance whatsapp_appliance_v2.py


For macOS/Linux you can omit --windowed. The built file will appear in the dist/ directory.

Usage
GUI mode

To run the graphical interface:

python3 whatsapp_appliance_v2.py --gui


In the GUI you can choose between two workflows:

Backup → extract → organise – use this when you have an encrypted or unencrypted backup. Provide the backup folder; if it’s encrypted, also enter the passphrase. Leaving the passphrase blank triggers unencrypted extraction. If you only need media for one contact, uncheck “All contacts” and enter the phone number or full JID (for example +3581234567890 or 12345@s.whatsapp.net). This triggers minimal extraction so only that contact’s media is copied. Enable Camera roll if you also want photos/videos from the device’s camera roll (they are stored under CameraRollDomain in Media/DCIM/*APPLE and Media/PhotoData/Mutations/DCIM/*APPLE).

Already extracted WhatsApp folder → organise – use this when you have manually extracted the folder AppDomainGroup-group.net.whatsapp.WhatsApp.shared from a backup. Simply point the tool to that folder and choose an output directory.

Command‑line mode

Run python3 whatsapp_appliance_v2.py --help to see all options. Common examples:

– Single contact from a backup:

python3 whatsapp_appliance_v2.py \
  --backup /path/to/itunes/backup \
  --extract /path/to/working/extract \
  --out /path/to/output \
  --jid +3581234567890 \
  --passphrase "your-backup-password" \  # omit or leave blank for unencrypted backups
  --apply


Replace +1234567890 with the desired phone number or full JID; omit --apply for a dry run. Without --jid, the tool processes all contacts.

Include the camera roll:

python3 whatsapp_appliance_v2.py \
  --backup /path/to/itunes/backup \
  --extract /path/to/working/extract \
  --out /path/to/output \
  --all \
  --camera \
  --passphrase "your-backup-password" \  # omit or leave blank for unencrypted backups
  --apply


Unencrypted backups: Copy the AppDomainGroup-group.net.whatsapp.WhatsApp.shared folder from your backup (and optionally the CameraRollDomain/Media/DCIM folder) to a working directory and run in extracted mode:

python3 whatsapp_appliance_v2.py \
  --extracted /path/to/AppDomainGroup-group.net.whatsapp.WhatsApp.shared \
  --out /path/to/output \
  --jid +1234567890 \
  --apply

Notes

Minimal extraction: When you specify a single JID and do not tick “All contacts,” the program reads the backup manifest but only extracts ChatStorage.sqlite and Message/Media/<jid>/ for that contact. This speeds up processing and reduces disk usage.

Camera roll: Camera roll media live under the CameraRollDomain in the backup manifest and the directories Media/DCIM/*APPLE and Media/PhotoData/Mutations/DCIM/*APPLE. Selecting this option will organise these files into Camera Roll and Camera Roll/Videos folders in your output.

Encrypted vs unencrypted: Encrypted backups contain more data (such as health and log information) than unencrypted backups. Decryption does add a small amount of overhead but the difference in extraction time for large media files is usually modest.

Unencrypted backups are faster: When you leave the passphrase blank and the tool operates on an unencrypted backup, it copies hashed files directly from the backup directory. Since no decryption is required, the extraction phase is noticeably faster, particularly for large collections of photos and videos. The trade‑off is that unencrypted backups omit certain categories of data and are less secure.

License

This project is released under the MIT License. It uses the iphone_backup_decrypt library, which is also MIT‑licensed and incorporates a BSD 3‑Clause component. The original license texts are included in the repository.
