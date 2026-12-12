# OK POS

**A simple, affordable point-of-sale system for Malaysian F&B.**

OK POS runs in the browser on any tablet or phone. It is built for kopitiams, noodle shops, cafés and food stalls: staff take orders, the kitchen gets a printed ticket, customers can order by scanning a QR code at their table, and the owner sees today's sales. One server can host many restaurants, each with its own account.

> Cheaper. Simpler. Made in Malaysia. 🇲🇾

---

## Features

### Ordering
- **Table view.** See which tables are free or busy at a glance.
- **List or icon view.** Switch the menu between a list or Finder-style icon boxes with food photos. Tap a dish to pick noodles, size, add-ons and quantity.
- **Custom items.** Add one-off items that aren't on the menu.
- **Move tables, cancel orders, re-enter old bills.**

### QR ordering
- Every table gets its own QR code.
- Customers order from their own phone, and the order waits for staff to accept and send it to the kitchen.

### Kitchen and receipt printing
- Prints to 58/80 mm thermal printers over **Bluetooth** (Web Bluetooth) or **USB** (Web Serial) using ESC/POS.
- Chinese text is printed as an image, so it looks correct on any printer.
- **Shared printer.** One tablet holds the printer. Other tablets send print jobs through the server and the printer tablet prints them.
- **Auto-reconnect.** The tablet remembers its printer and reconnects by itself if the link drops.

### Billing and money
- Bills with tax lines, discounts and vouchers.
- Payment QR (for example DuitNow) shown on the bill screen.
- Cash drawer: open/close the day, add or take out cash, with reasons.
- Close-day summary and printed reports.

### Reports
- Earnings report, item sales report and best sellers.
- CSV export.
- The earnings log is kept separately, so clearing history never deletes sales records.

### E-Invoice (LHDN), phase 1
- Customers scan the QR on their receipt to request an e-invoice.
- The shop sees the requests and exports what it needs for submission.

### Offline mode
- If the server can't be reached, tablets keep taking orders.
- Orders are saved on the tablet and sent automatically when the connection is back.
- A unique id on every order stops the same order being added twice.
- Billing, accepting QR orders and admin need a connection.

### Multi-restaurant (SaaS)
- Each restaurant signs up with its own username and password.
- Each account has its own admin PIN and staff PIN.
- Every account's data is stored in its own folder.

### Owner console (`/owner/`)
A separate login for the person running OK POS:
- **Dashboard:** accounts, active and suspended shops, overdue payments, expected monthly revenue, payments received, shops online now, sales across all shops, and server RAM/CPU/disk.
- **Accounts:** plan, price, paid-until date, contact details and private notes.
- **Record payment:** extends the paid-until date and keeps a payment history.
- **Notices:** a yellow reminder on a shop's POS, such as "payment due soon". Nothing is blocked.
- **Suspend / unsuspend:** pick one of the ready-made reasons. The shop's tablets show a lock screen with the message in English, 中文 or BM, plus a WhatsApp button. No data is deleted.
- **Temporary passwords** for shops that forget theirs.
- **Activity log** of everything that happened.

### Other
- Three languages: **English, 中文, Bahasa Melayu**.
- Guided tour for new staff.
- Tablets reload by themselves only when the staff page actually changes, and only when idle.
- Safe saving: files are written atomically, changes for each restaurant are saved one at a time, and a failed save during billing is kept and retried, so no sale or drawer money is lost.

---

## Tech stack

| Part | What it uses |
|---|---|
| Backend | Python 3, Flask |
| Storage | JSON files (no database needed) |
| Frontend | One HTML page per screen, plain JavaScript and CSS |
| Printing | Web Bluetooth / Web Serial, ESC/POS |
| Libraries (CDN) | html2canvas, qrcodejs |

---

## Project structure

```
ok-pos/
├── app.py                  # Flask server: all routes and logic
├── templates/
│   ├── index.html          # Staff POS (tables, ordering, billing, admin)
│   ├── customer.html       # Customer QR ordering page
│   ├── account.html        # Restaurant sign-up / sign-in
│   ├── einvoice.html       # Customer e-invoice request page
│   ├── owner.html          # Owner console
│   └── suspended.html      # Lock screen for suspended accounts
├── static/
│   ├── favicon*.png / .ico # App icons
│   └── menu_photos/        # Uploaded dish photos
└── data/                   # Created automatically on first run
    ├── accounts.json       # All restaurant accounts
    ├── owner.json          # Owner console login and settings
    ├── secret_key.txt      # Session secret (keep private)
    └── accounts/<id>/      # One folder per restaurant: menu, orders, receipts, drawer...
```

---

## Getting started

### 1. Requirements
- Python 3.9 or newer
- Chrome or Edge on the tablets (needed for Bluetooth/USB printing)

### 2. Install
```bash
git clone https://github.com/<your-username>/ok-pos.git
cd ok-pos
pip install flask
pip install psutil        # optional: shows RAM/CPU in the owner console
```

### 3. Run
```bash
python app.py
```
The server starts on port **5001**. On a tablet connected to the same Wi-Fi, open:
```
http://<server-ip>:5001
```

For more stable use, run it with a production server instead:
```bash
pip install gunicorn
gunicorn -w 1 --threads 8 -b 0.0.0.0:5001 app:app      # Linux / macOS
```
On Windows, `waitress` works the same way (`waitress-serve --port=5001 app:app`).

> Use **one worker** (`-w 1`). The app keeps some live data in memory and uses locks inside one process.

### 4. First steps
1. Open the server address and **sign up** a restaurant. Choose an admin PIN and a staff PIN.
2. In **Admin → Menu**, add your dishes with photos, noodles, sizes and add-ons.
3. In **Settings**, connect the printer (Bluetooth or USB).
4. In **Tables**, press **Generate QR** and print a QR for each table.

### 5. Owner console
On first start, the server window prints a one-time setup code:
```
OK POS owner console: open /owner/ and use setup code  ABCD2345
```
Open `http://<server-ip>:5001/owner/`, enter the code, and create your owner login.

---

## Configuration

These settings are at the top of `app.py`:

| Setting | What it does |
|---|---|
| `PUBLIC_BASE_URL` | The public address printed in table QR codes, e.g. your domain or tunnel. Leave `''` to use the shop Wi-Fi address. |
| `STAFF_LOCAL_ONLY` | `True` = people coming through the internet can only open the customer ordering page. The staff screen and owner console only work on the shop Wi-Fi. |
| `TRIAL_DAYS` | Free trial length for new sign-ups (default 14). |

Environment variables (optional):

| Variable | What it does |
|---|---|
| `PUBLIC_BASE_URL` | Overrides the setting above |
| `POS_SECRET_KEY` | Session secret. If not set, one is created in `data/secret_key.txt` |

---

## Letting customers order from mobile data

Customers scanning a table QR need to reach the server from the internet. Options:
- A tunnel (for example VS Code / Microsoft Dev Tunnels or Cloudflare Tunnel) pointing to port 5001.
- A cloud server with your own domain.

Set `PUBLIC_BASE_URL` to that address, restart, then generate new table QRs.

---

## Hardware tips

- **Server:** any PC or laptop. Keep at least **30 GB of free disk space** and avoid running heavy apps (for example local AI models) during opening hours. A full disk or full RAM slows every tablet.
- **Tablets:** 3–4 GB RAM or more works smoothly. 1 GB devices struggle with modern Chrome.
- **Printer tablet:** connect the printer to your strongest tablet, because it prints for every device.
- **Printer:** any ESC/POS thermal printer with Bluetooth or USB.

### Keep the printer connected after a page refresh (Android)
Open `chrome://flags` (or `edge://flags`), enable **"Use the new permissions backend for Web Bluetooth"** and **"Experimental Web Platform features"**, restart the browser, then connect the printer once.

---

## Backups

All data lives in the `data/` folder. Back it up regularly by copying the whole folder while the server is stopped, or use a scheduled copy.

**Never commit `data/` to Git.** It contains passwords (hashed), the session secret and customer orders. Add this to `.gitignore`:
```
data/
static/menu_photos/
__pycache__/
*.pyc
```

---

## Roadmap

- [ ] E-Invoice phase 2: one-click submission to LHDN MyInvois
- [ ] Delivery platform orders (Grab, foodpanda, ShopeeFood)
- [ ] Split bill and refunds
- [ ] Lite mode for low-memory tablets
- [ ] Automatic archiving of old logs

---

## Author

Built by **Zhi Yang**, Diploma in Software Engineering, Asia Pacific University (APU), Malaysia.
First customer: One Kee Hokkien Mee, Kepong.

---

## License

All rights reserved. This code is shared for viewing only. Please contact the author before using it commercially.
