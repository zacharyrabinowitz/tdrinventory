WINDOWS SETUP

1) Open VS Code in this folder.

2) Create virtual environment:
   py -m venv .venv

3) Activate it:
   .venv\Scripts\activate

4) Install dependencies:
   pip install -r requirements.txt

5) Run:
   py app.py

6) Open:
   http://127.0.0.1:5000

Default admin user created automatically:
- username: owner
- password: ChangeMe123

Break-glass admin:
- username: admin
- password: admin123

PRODUCT MIX IMPORT

With inventory-edit permission, open Product Mix from Items and upload a POS
product mix ZIP containing
Items.csv. Review the proposed inventory links and creation choices, then
confirm. Open items default to no inventory change. New inventory starts at
zero; quantities sold are never treated as stock. Average prices are stored as
selling prices and update linked beer pour prices. Item COGS is stored in the
product catalog, not as a per-keg cost; blank values do not erase prior costs.
Imported report sections can be viewed in the app, and the original ZIP can
be downloaded. Uploading the same ZIP again does not import it twice.

BULK DELETE BEERS

Administrators can select beers under Bulk delete beers on the Beer Taps page.
Deleting removes their tap assignments, backstock, and all linked beer orders,
including history. Product-mix reports remain, with deleted beer links cleared.
This cannot be undone; download a backup from Admin > Audit Log first.
