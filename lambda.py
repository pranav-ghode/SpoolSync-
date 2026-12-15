lamda.py: 


import json
import os
import uuid
import hashlib
import boto3
from datetime import datetime, timezone
from decimal import Decimal
from botocore.exceptions import ClientError

# ==========================================
# CONFIGURATION
# ==========================================

AWS_REGION = os.environ.get("AWS_REGION", "ap-south-1")

THREAD_TABLE_NAME = os.environ.get(
    "THREAD_TABLE", "ThreadInventory"
)

CUSTOMER_TABLE_NAME = os.environ.get(
    "CUSTOMER_TABLE", "CustomerRequirements"
)

BUCKET = os.environ["S3_BUCKET"]

dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
s3 = boto3.client("s3", region_name=AWS_REGION)

thread_table = dynamodb.Table(THREAD_TABLE_NAME)
customer_table = dynamodb.Table(CUSTOMER_TABLE_NAME)
catalog_table = dynamodb.Table("ThreadColorCatalog")
# Actual ThreadInventory DynamoDB partition key.
THREAD_PK = "ThreadInventory"

# ==========================================
# HELPERS
# ==========================================

def json_serializer(value):
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def response(status_code, data):
    """
    Lambda Function URL manages CORS.
    Do not add Access-Control-Allow-Origin here,
    otherwise duplicate CORS headers may occur.
    """
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json"
        },
        "body": json.dumps(data, default=json_serializer)
    }


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def validate_hex(value):
    if not isinstance(value, str):
        raise ValueError("HEX colour must be a string")

    value = value.strip().upper()

    if len(value) != 7 or not value.startswith("#"):
        raise ValueError("Invalid HEX colour. Example: #4169E1")

    try:
        int(value[1:], 16)
    except ValueError:
        raise ValueError("Invalid HEX colour. Example: #4169E1")

    return value


def hex_to_rgb(hex_code):
    return {
        "r": int(hex_code[1:3], 16),
        "g": int(hex_code[3:5], 16),
        "b": int(hex_code[5:7], 16)
    }


def generate_thread_id():
    unique_value = str(uuid.uuid4())
    digest = hashlib.sha256(unique_value.encode()).hexdigest()
    return "TS-" + digest[:12].upper()


def get_body(event):
    body = event.get("body", {})

    if isinstance(body, str):
        return json.loads(body) if body else {}

    if isinstance(body, dict):
        return body

    return {}

# ==========================================
# THREAD COLOUR CATALOGUE
# ==========================================

COLOR_FAMILIES = {
    "RED": ("Red", "#D62828"),
    "MAROON": ("Maroon", "#800000"),
    "PINK": ("Pink", "#E75480"),
    "ORANGE": ("Orange", "#F57C00"),
    "PEACH": ("Peach", "#FFCBA4"),
    "YELLOW": ("Yellow", "#F4D03F"),
    "GOLD": ("Gold", "#D4AF37"),
    "GREEN": ("Green", "#228B22"),
    "OLIVE": ("Olive", "#808000"),
    "MINT": ("Mint", "#98FF98"),
    "TEAL": ("Teal", "#008080"),
    "BLUE": ("Blue", "#0000FF"),
    "NAVY": ("Navy", "#000080"),
    "PURPLE": ("Purple", "#800080"),
    "BROWN": ("Brown", "#8B4513")
}


def blend_color(color, target, amount):
    return tuple(
        round(color[i] * (1 - amount) + target[i] * amount)
        for i in range(3)
    )


def rgb_to_hex(rgb):
    return "#{:02X}{:02X}{:02X}".format(*rgb)


def seed_color_catalog():
    items = []

    for family_id, (family_name, base_hex) in COLOR_FAMILIES.items():

        base_rgb = tuple(
            int(base_hex[i:i + 2], 16)
            for i in (1, 3, 5)
        )

        for shade_number in range(1, 11):

            if shade_number <= 5:
                # Darker shades approaching the base colour.
                amount = (5 - shade_number) * 0.13
                rgb = blend_color(
                    base_rgb,
                    (0, 0, 0),
                    amount
                )
            else:
                # Lighter shades approaching white.
                amount = (shade_number - 5) * 0.17
                rgb = blend_color(
                    base_rgb,
                    (255, 255, 255),
                    amount
                )

            hex_code = rgb_to_hex(rgb)

            color_id = f"{family_id}-{shade_number:02d}"

            items.append({
                "colorId": color_id,
                "colorName": f"{family_name} {shade_number:02d}",
                "colorFamily": family_name,
                "hexCode": hex_code,
                "rgb": {
                    "r": rgb[0],
                    "g": rgb[1],
                    "b": rgb[2]
                },
                "source": "ThreadSense reference palette"
            })

    with catalog_table.batch_writer(
        overwrite_by_pkeys=["colorId"]
    ) as batch:
        for item in items:
            batch.put_item(Item=item)

    return {
        "message": "Colour catalogue seeded successfully",
        "families": len(COLOR_FAMILIES),
        "shades": len(items)
    }


def list_color_catalog():
    items = []
    scan_kwargs = {}

    while True:
        result = catalog_table.scan(**scan_kwargs)
        items.extend(result.get("Items", []))

        last_key = result.get("LastEvaluatedKey")
        if not last_key:
            break

        scan_kwargs["ExclusiveStartKey"] = last_key

    items.sort(key=lambda item: item["colorId"])

    return {
        "colors": items,
        "count": len(items)
    }


# ==========================================
# AUTOMATIC CUPBOARD LOCATION
# ==========================================

def allocate_location():
    """
    Atomically increments a counter stored in the
    ThreadInventory table.

    Counter item:
        ThreadInventory = __COUNTER__

    10 bins per shelf.
    5 shelves per rack.
    """

    result = thread_table.update_item(
        Key={
            THREAD_PK: "__COUNTER__"
        },
        UpdateExpression="ADD nextSlot :one",
        ExpressionAttributeValues={
            ":one": Decimal(1)
        },
        ReturnValues="UPDATED_NEW"
    )

    slot = int(result["Attributes"]["nextSlot"])

    bin_number = ((slot - 1) % 10) + 1
    shelf_number = (((slot - 1) // 10) % 5) + 1
    rack_number = ((slot - 1) // 50) + 1

    return (
        f"TS-R{rack_number:02d}"
        f"-S{shelf_number:02d}"
        f"-B{bin_number:03d}"
    )


# ==========================================
# REGISTER THREAD
# ==========================================

def register_thread(data):
    color_name = str(data.get("colorName", "")).strip()

    if not color_name:
        raise ValueError("Colour name is required")

    hex_code = validate_hex(data.get("hexCode"))

    try:
        quantity = int(data.get("quantity", 1))
    except (ValueError, TypeError):
        raise ValueError("Quantity must be a whole number")

    if quantity < 1:
        raise ValueError("Quantity must be at least 1")

    image_key = data.get("imageKey")

    if image_key is not None:
        if not isinstance(image_key, str) or not image_key.startswith("threads/"):
            raise ValueError("Invalid image key")

    thread_id = generate_thread_id()
    location = allocate_location()
    rgb = hex_to_rgb(hex_code)

    item = {
        THREAD_PK: thread_id,
        "threadId": thread_id,
        "colorName": color_name,
        "hexCode": hex_code,
        "rgb": rgb,
        "quantity": quantity,
        "location": location,
        "status": "AVAILABLE",
        "imageKey": image_key or "",
        "createdAt": now_iso()
    }

    thread_table.put_item(Item=item)

    return {
        "message": "Thread registered successfully",
        "thread": item,
        "threadId": thread_id,
        "location": location
    }


# ==========================================
# LIST THREADS
# ==========================================

def list_threads():
    items = []
    scan_kwargs = {}

    while True:
        result = thread_table.scan(**scan_kwargs)

        items.extend(result.get("Items", []))

        last_key = result.get("LastEvaluatedKey")

        if not last_key:
            break

        scan_kwargs["ExclusiveStartKey"] = last_key

    # Hide the internal cupboard counter and derive the displayed stock status
    # from quantity so it cannot become stale after a stock adjustment.
    visible_items = []
    for item in items:
        if item.get(THREAD_PK) == "__COUNTER__":
            continue

        item = dict(item)
        try:
            quantity = int(item.get("quantity", 0))
        except (TypeError, ValueError):
            quantity = 0

        if quantity <= 0:
            item["status"] = "OUT_OF_STOCK"
        elif quantity <= 2:
            item["status"] = "LOW_STOCK"
        else:
            item["status"] = "AVAILABLE"

        visible_items.append(item)

    items = visible_items

    items.sort(
        key=lambda item: item.get("createdAt", ""),
        reverse=True
    )

    return {
        "threads": items,
        "count": len(items)
    }


# ==========================================
# ADJUST THREAD STOCK
# ==========================================

def adjust_thread_stock(data):
    """Atomically consume or restock whole spools for an existing thread."""
    thread_id = str(data.get("threadId", "")).strip()
    if not thread_id:
        raise ValueError("Thread ID is required")

    operation = str(data.get("operation", "")).strip().lower()
    if operation not in {"consume", "restock"}:
        raise ValueError("Operation must be 'consume' or 'restock'")

    raw_amount = data.get("amount", 1)
    if isinstance(raw_amount, bool):
        raise ValueError("Amount must be a positive whole number")
    try:
        amount = int(raw_amount)
        if float(raw_amount) != amount:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Amount must be a positive whole number")

    if amount < 1:
        raise ValueError("Amount must be at least 1 spool")

    names = {
        "#pk": THREAD_PK,
        "#threadId": "threadId",
        "#quantity": "quantity",
        "#updatedAt": "updatedAt"
    }
    values = {
        ":threadId": thread_id,
        ":amount": Decimal(amount),
        ":updatedAt": now_iso()
    }

    if operation == "consume":
        update_expression = "SET #quantity = #quantity - :amount, #updatedAt = :updatedAt"
        condition_expression = (
            "attribute_exists(#pk) AND #threadId = :threadId AND #quantity >= :amount"
        )
    else:
        values[":zero"] = Decimal(0)
        update_expression = (
            "SET #quantity = if_not_exists(#quantity, :zero) + :amount, "
            "#updatedAt = :updatedAt"
        )
        condition_expression = "attribute_exists(#pk) AND #threadId = :threadId"

    try:
        result = thread_table.update_item(
            Key={THREAD_PK: thread_id},
            UpdateExpression=update_expression,
            ConditionExpression=condition_expression,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW"
        )
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code")
        if code == "ConditionalCheckFailedException":
            if operation == "consume":
                raise ValueError(
                    "Not enough stock available, or the Thread ID does not exist."
                ) from error
            raise ValueError("Thread ID was not found in inventory") from error
        raise

    updated = result.get("Attributes", {})
    new_quantity = int(updated.get("quantity", 0))
    status = (
        "OUT_OF_STOCK" if new_quantity <= 0
        else "LOW_STOCK" if new_quantity <= 2
        else "AVAILABLE"
    )

    return {
        "message": "Thread stock updated successfully",
        "threadId": thread_id,
        "operation": operation,
        "adjustedBy": amount,
        "quantity": new_quantity,
        "status": status
    }


# ==========================================
# COLOUR MATCHING - CIE76 DELTA E
# ==========================================

# Initial practical thresholds. Calibrate with real thread/fabric samples.
CLOSE_MATCH_DELTA_E = 12.0
APPROX_MATCH_DELTA_E = 22.0


def rgb_to_lab(rgb):
    """
    Convert sRGB (0-255) to CIELAB using the D65 reference white.
    This is a standard CIE76-compatible conversion and requires no
    external Python packages.
    """
    def pivot_rgb(value):
        value = value / 255.0
        return ((value + 0.055) / 1.055) ** 2.4 if value > 0.04045 else value / 12.92

    red, green, blue = [pivot_rgb(rgb[channel]) for channel in ("r", "g", "b")]

    # sRGB to XYZ, D65
    x = (red * 0.4124564 + green * 0.3575761 + blue * 0.1804375) / 0.95047
    y = (red * 0.2126729 + green * 0.7151522 + blue * 0.0721750) / 1.00000
    z = (red * 0.0193339 + green * 0.1191920 + blue * 0.9503041) / 1.08883

    def pivot_xyz(value):
        delta = 6.0 / 29.0
        if value > delta ** 3:
            return value ** (1.0 / 3.0)
        return value / (3.0 * delta ** 2) + 4.0 / 29.0

    fx, fy, fz = pivot_xyz(x), pivot_xyz(y), pivot_xyz(z)

    return {
        "l": 116.0 * fy - 16.0,
        "a": 500.0 * (fx - fy),
        "b": 200.0 * (fy - fz)
    }


def delta_e_76(lab1, lab2):
    """CIE76 colour difference between two CIELAB colours."""
    return (
        (lab1["l"] - lab2["l"]) ** 2
        + (lab1["a"] - lab2["a"]) ** 2
        + (lab1["b"] - lab2["b"]) ** 2
    ) ** 0.5


def find_matching_threads(data):
    requested_hex = validate_hex(data.get("hexCode"))
    requested_rgb = hex_to_rgb(requested_hex)
    requested_lab = rgb_to_lab(requested_rgb)

    result = list_threads()
    close_matches = []
    approximate_matches = []
    unsuitable_matches = []

    for item in result["threads"]:
        try:
            quantity = int(item.get("quantity", 0))
            if quantity <= 0:
                continue

            stored_hex = validate_hex(item.get("hexCode"))
            stored_rgb = hex_to_rgb(stored_hex)
            stored_lab = rgb_to_lab(stored_rgb)
            difference = round(delta_e_76(requested_lab, stored_lab), 2)

            match = {
                "threadId": item.get("threadId"),
                "colorName": item.get("colorName"),
                "hexCode": stored_hex,
                "location": item.get("location"),
                "quantity": quantity,
                # Keep "distance" for compatibility with older frontend code.
                "distance": difference,
                "deltaE": difference
            }

            if difference <= CLOSE_MATCH_DELTA_E:
                match["matchType"] = "CLOSE"
                close_matches.append(match)
            elif difference <= APPROX_MATCH_DELTA_E:
                match["matchType"] = "APPROXIMATE"
                approximate_matches.append(match)
            else:
                match["matchType"] = "UNSUITABLE"
                unsuitable_matches.append(match)

        except (ValueError, TypeError, KeyError):
            # Skip malformed inventory entries without failing the search.
            continue

    close_matches.sort(key=lambda item: item["deltaE"])
    approximate_matches.sort(key=lambda item: item["deltaE"])
    unsuitable_matches.sort(key=lambda item: item["deltaE"])

    # "matches" contains only shades within the acceptable threshold.
    # Approximate and unsuitable results are returned separately so the
    # interface can label them honestly rather than recommending them.
    return {
        "requestedHex": requested_hex,
        "matchingMethod": "CIE76 Delta E (CIELAB, D65)",
        "thresholds": {
            "close": CLOSE_MATCH_DELTA_E,
            "approximate": APPROX_MATCH_DELTA_E
        },
        "matches": close_matches + approximate_matches,
        "closeMatches": close_matches,
        "approximateMatches": approximate_matches,
        "unsuitableMatches": unsuitable_matches[:5],
        "count": len(close_matches) + len(approximate_matches)
    }


# ==========================================
# SAVE CUSTOMER REQUIREMENT
# ==========================================

def save_customer_requirement(data):
    customer_name = str(data.get("customerName", "")).strip()

    if not customer_name:
        raise ValueError("Customer name is required")

    order_description = str(
        data.get("orderDescription", "")
    ).strip()

    requested_hex = validate_hex(data.get("requestedHex"))

    reference_image = data.get("referenceImage") or ""

    if reference_image and (
        not isinstance(reference_image, str)
        or not reference_image.startswith("threads/")
    ):
        raise ValueError("Invalid reference image key")

    matched_thread_id = data.get("matchedThreadId")

    requirement_id = "REQ-" + uuid.uuid4().hex[:12].upper()

    item = {
        "requirementId": requirement_id,
        "customerName": customer_name,
        "orderDescription": order_description,
        "requestedHex": requested_hex,
        "referenceImage": reference_image,
        "matchedThreadId": matched_thread_id or "",
        "status": "PENDING",
        "createdAt": now_iso()
    }

    customer_table.put_item(Item=item)

    return {
        "message": "Customer requirement saved successfully",
        "requirementId": requirement_id
    }


# ==========================================
# LIST CUSTOMER REQUIREMENTS
# ==========================================

def list_customer_requirements():
    """Return saved customer requirements, newest first."""
    requirements = []
    scan_kwargs = {}

    # DynamoDB Scan is paginated; continue until every page is read.
    while True:
        result = customer_table.scan(**scan_kwargs)
        requirements.extend(result.get("Items", []))

        last_key = result.get("LastEvaluatedKey")
        if not last_key:
            break

        scan_kwargs["ExclusiveStartKey"] = last_key

    requirements.sort(
        key=lambda item: item.get("createdAt", ""),
        reverse=True
    )

    return {
        "requirements": requirements,
        "count": len(requirements)
    }


# ==========================================
# GENERATE S3 PRESIGNED UPLOAD URL
# ==========================================

def generate_upload_url(data):
    content_type = data.get("contentType", "image/jpeg")

    allowed_types = {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/webp": "webp"
    }

    if content_type not in allowed_types:
        raise ValueError(
            "Unsupported image format. Use JPEG, PNG or WebP."
        )

    image_key = (
        "threads/"
        + uuid.uuid4().hex
        + "."
        + allowed_types[content_type]
    )

    # The Content-Type is signed into this URL.
    # The browser MUST send exactly the same header.
    upload_url = s3.generate_presigned_url(
        ClientMethod="put_object",
        Params={
            "Bucket": BUCKET,
            "Key": image_key,
            "ContentType": content_type
        },
        ExpiresIn=300,
        HttpMethod="PUT"
    )

    return {
        "uploadUrl": upload_url,
        "imageKey": image_key,
        "expiresIn": 300,
        "contentType": content_type
    }


# ==========================================
# MAIN LAMBDA HANDLER
# ==========================================

def lambda_handler(event, context):

    try:
        data = get_body(event)
        action = data.get("action")

        if action == "register_thread":
            result = register_thread(data)

        elif action == "list_threads":
            result = list_threads()

        elif action == "adjust_stock":
            result = adjust_thread_stock(data)

        elif action == "search_threads":
            result = find_matching_threads(data)

        elif action == "save_requirement":
            result = save_customer_requirement(data)

        elif action == "list_requirements":
            result = list_customer_requirements()

        elif action == "generate_upload_url":
            result = generate_upload_url(data)
        elif action == "seed_color_catalog":
            result = seed_color_catalog()

        elif action == "list_color_catalog":    
            result = list_color_catalog()
        else:
            return response(
                400,
                {
                    "error": "Unknown action",
                    "receivedAction": action
                }
            )

        return response(200, result)

    except ValueError as error:
        return response(400, {"error": str(error)})

    except ClientError as error:
        print("AWS error:", error.response.get("Error", {}))

        return response(
            500,
            {
                "error": "AWS service error",
                "details": error.response.get("Error", {}).get(
                    "Message", "Unknown AWS error"
                )
            }
        )

    except Exception as error:
        print("Unexpected error:", repr(error))

        return response(
            500,
            {
                "error": "Internal server error",
                "details": str(error)
            }
        )
