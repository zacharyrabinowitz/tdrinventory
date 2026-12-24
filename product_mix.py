"""Parsing for the POS product mix ZIP export."""

import csv
import io
import zipfile
from decimal import Decimal, InvalidOperation


MAX_ARCHIVE_BYTES = 5 * 1024 * 1024
MAX_CONTENT_BYTES = 20 * 1024 * 1024
MAX_ITEMS = 2000


def _number(value, label):
    value = (value or "").strip()
    if not value:
        return None
    if len(value) > 50:
        raise ValueError(f"Invalid {label}: value is too long")
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid {label}: {value!r}") from exc
    if not number.is_finite() or number < 0 or number > Decimal("1000000000"):
        raise ValueError(f"Invalid {label}: {value!r}")
    return str(number)


def parse_product_mix(raw):
    if len(raw) > MAX_ARCHIVE_BYTES:
        raise ValueError("The ZIP file exceeds the 5 MB limit.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise ValueError("The file is not a valid ZIP archive.") from exc

    with archive:
        entries = archive.infolist()
        if sum(entry.file_size for entry in entries) > MAX_CONTENT_BYTES:
            raise ValueError("The uncompressed report exceeds the 20 MB limit.")
        files = [entry for entry in entries if entry.filename.replace("\\", "/").split("/")[-1].lower() == "items.csv"]
        if len(files) != 1:
            raise ValueError("The ZIP must contain exactly one Items.csv file.")
        try:
            contents = archive.read(files[0]).decode("utf-8-sig")
            open_files = [entry for entry in entries if entry.filename.replace("\\", "/").split("/")[-1].lower() == "open items.csv"]
            if len(open_files) > 1:
                raise ValueError("The ZIP contains multiple Open items.csv files.")
            open_contents = archive.read(open_files[0]).decode("utf-8-sig") if open_files else ""
        except (UnicodeDecodeError, RuntimeError, zipfile.BadZipFile) as exc:
            raise ValueError("Items.csv could not be read as UTF-8 CSV.") from exc

    reader = csv.DictReader(io.StringIO(contents, newline=""))
    required = {"masterId", "itemGuid", "Item", "Sales Category", "Qty sold", "Avg. price", "Item COGS"}
    if not reader.fieldnames or not required.issubset(reader.fieldnames):
        raise ValueError("Items.csv is missing required product mix columns.")
    products = []
    seen = set()
    for row in reader:
        name = (row.get("Item") or "").strip()
        if not name:
            continue
        guid = (row.get("itemGuid") or "").strip()
        if not guid or guid in seen:
            raise ValueError(f"Missing or duplicate itemGuid for {name}.")
        seen.add(guid)
        if len(name) > 200 or len(guid) > 100 or len((row.get("Sales Category") or "").strip()) > 100:
            raise ValueError(f"Product name, category, or ID is too long: {name[:80]}.")
        products.append({
            "guid": "item:" + guid,
            "name": name,
            "category": (row.get("Sales Category") or "").strip(),
            "price": _number(row.get("Avg. price"), "average price"),
            "item_cogs": _number(row.get("Item COGS"), "item COGS"),
            "quantity": (row.get("Qty sold") or "").strip(),
            "open_item": False,
        })
        if len(products) > MAX_ITEMS:
            raise ValueError(f"Report exceeds the {MAX_ITEMS} product limit.")
    if not products:
        raise ValueError("Items.csv contains no products.")
    if open_contents.strip():
        open_reader = csv.DictReader(io.StringIO(open_contents, newline=""))
        required_open = {"itemGuid", "Open item", "Sales Category", "Qty sold", "Avg. price"}
        if not open_reader.fieldnames or not required_open.issubset(open_reader.fieldnames):
            raise ValueError("Open items.csv is missing required product mix columns.")
        for row in open_reader:
            name = (row.get("Open item") or "").strip()
            if not name:
                continue
            category = (row.get("Sales Category") or "").strip()
            guid = (row.get("itemGuid") or "").strip()
            if not guid or len(guid) > 100 or len(name) > 200 or len(category) > 100:
                raise ValueError(f"Invalid open-item ID, name, or category: {name[:80]}.")
            key = f"open:{guid}:{category.casefold()}:{name.casefold()}"
            if key in seen:
                raise ValueError(f"Duplicate open item: {name}.")
            seen.add(key)
            products.append({
                "guid": key, "name": name, "category": category,
                "price": _number(row.get("Avg. price"), "average price"),
                "item_cogs": None, "quantity": (row.get("Qty sold") or "").strip(),
                "open_item": True,
            })
            if len(products) > MAX_ITEMS:
                raise ValueError(f"Report exceeds the {MAX_ITEMS} product limit.")
    return products
