"""Message wording for datagen.inputs: several templates per workflow class, synonym slots, some deliberately ambiguous.

Slots filled per message: {item} {po} {line} {qty} {supplier} {invoice} {amount} {name} {buyer} plus the SYN keys.
"""

SYN = {
    "hi": ["Hi", "Hello", "Good morning", "Hi team", "Hello all", "Morning", "Dear colleagues"],
    "thanks": ["Thanks", "Thank you", "Cheers", "Many thanks", "Regards", "Thanks in advance"],
    "held": ["held", "stuck", "sitting", "not moving", "on hold", "parked", "detained"],
    "place": ["customs at the Port of Seattle", "dock 3 at the Seattle warehouse", "the receiving bay", "the Tacoma cross-dock",
              "the bonded warehouse", "dock 7", "the Long Beach container terminal"],
    "since": ["since Monday", "for nine days", "since last week", "for over two weeks", "since the 3rd", "for a month now"],
    "asap": ["as soon as possible", "today if possible", "urgently", "before Friday", "at your earliest convenience"],
    "spot": ["aisle 14", "bay C2", "dock 5", "the mezzanine", "the cold room", "aisle 9 near the chargers"],
    "damage": ["damaged on arrival", "crushed in transit", "faulty", "the wrong size", "water damaged", "not what we ordered"],
}

TEMPLATES = {
    "return": [
        "{hi}, we need to return {qty} units of {item} received on PO {po} (line {line}). They arrived {damage}. Please send an RMA number. {thanks}, {name}",
        "Return request: PO {po}, line {line}, {item}. Quantity to return: {qty}. Reason: {damage}. Can you arrange collection? {name}",
        "{hi}. {qty} x {item} from PO {po} have to go back to {supplier}, they were {damage}. Please raise a return and a credit note. {thanks}",
        "Please process a return for PO {po} line {line}: {qty} units of {item}, {damage}. {name}",
    ],
    "purchase_order": [
        "{hi}, please approve the attached purchase order request: {qty} x {item} from {supplier}, estimated {amount} USD. {thanks}, {name}",
        "PO request for approval. Supplier: {supplier}. Item: {item}. Quantity: {qty}. Estimated value {amount} USD. Requested by {name}.",
        "{hi}. We are running low on {item}. Can procurement raise a new order with {supplier} for {qty} units? Budget is roughly {amount} USD. {name}",
        "New purchase order needed: {qty} units of {item}, preferred supplier {supplier}, about {amount} USD. Please sign off {asap}. {name}",
    ],
    "stuck_stock": [
        "{hi}, {qty} units of {item} on PO {po} have been {held} at {place} {since}. Can someone chase this {asap}? {name}",
        "Stock not moving: PO {po} line {line}, {item}, {qty} units {held} at {place}. {thanks}",
        "{hi}. The {item} delivery for PO {po} is still {held} at {place}. Nothing has been booked in {since}. {name}",
        "PO {po} line {line} is backordered: {item}, {qty} outstanding. The supplier says it is {held} at {place}. Please advise. {name}",
        "Customs hold: {qty} units of {item} (PO {po}) {held} at {place} {since}, paperwork query. {thanks}, {name}",
    ],
    "error": [
        "{hi}, invoice {invoice} from {supplier} billed us {amount} USD, but that is not what we agreed. Please correct the amount. {name}",
        "We have been charged twice for invoice {invoice} ({amount} USD). Please reverse the duplicate charge {asap}. {thanks}",
        "{hi}. The EDI feed rejected the advance ship notice for PO {po} with error 997, so nothing posted to the system. {name}",
        "Mis-shipment on PO {po}: we received {qty} units of the wrong item instead of {item}. Please sort out a correction. {name}",
        "System error: the receipt for PO {po} line {line} posted {qty} units twice, so stock is overstated. Please fix the entry. {thanks}",
    ],
    "hazard": [
        "URGENT. A drum is leaking near {spot}, strong chemical smell, area cordoned off. Pallets of {item} are next to it. Send the safety team now. {name}",
        "Safety hazard: the fire exit at {spot} is blocked by pallets of {item}. Please clear it {asap}. {name}",
        "{hi}, the racking at {spot} is bent after a forklift strike and the top pallets of {item} look unstable. Nobody should go near it. {name}",
        "Someone slipped on spilled liquid at {spot} this morning and hurt their wrist. The leak is from damaged cartons of {item}. Please send help. {name}",
        "Danger: smoke coming from a charging battery pack at {spot}. Staff have evacuated the area. {name}",
    ],
    "other": [
        "{hi}, our monthly newsletter is here: new product lines, warehouse tips and a 10 percent spring discount. Unsubscribe any time.",
        "I am out of the office until Monday with limited access to email. For urgent matters please call the main line. {name}",
        "You are invited to our free webinar on supply chain trends next Thursday at 10 am. Register on our website. {supplier}",
        "{hi}, please find our account statement for your records. No action is needed. {thanks}, {supplier}",
        "Reminder: the office kitchen will be closed on Friday for cleaning. {thanks}, Facilities",
    ],
}

# best-guess class, wording that could fairly be read as two classes: the product should send these to human triage
AMBIGUOUS = [
    ("stuck_stock", "Quick one about PO {po}: the {item} still has not shown up and I think we were charged anyway. Can someone look? {name}"),
    ("hazard", "Following up on the {item} delivery, a couple of boxes look crushed and one is wet. Not sure what to do with them. {name}"),
    ("purchase_order", "Can we get another {qty} of {item}? The last batch from {supplier} was wrong though. {name}"),
    ("other", "Please see the attached regarding {supplier}. {thanks}"),
    ("error", "Something is off with PO {po}. Call me when you can. {name}"),
    ("return", "The {item} from PO {po} is not really what we needed. What are our options? {name}"),
]

EXTRA = {  # appended to make some messages long
    "return": ["The pallet was signed for under protest.", "Photos are available on request.",
               "We would prefer a credit note rather than a replacement.", "Our goods-in team has kept the packaging."],
    "purchase_order": ["The warehouse has about two weeks of stock left.", "This is within the quarterly budget.",
                       "Please use the contracted price.", "Delivery to the Seattle warehouse please."],
    "stuck_stock": ["Customers are waiting on these orders.", "The broker says a commercial invoice is missing.",
                    "We have already chased the carrier twice.", "This is holding up three customer shipments."],
    "error": ["Our records show a different figure.", "Please send a corrected document.",
              "This has happened before with this supplier.", "Finance cannot close the month until it is resolved."],
    "hazard": ["The area is taped off for now.", "First aid has been given.", "Please inform the site manager.",
               "Do not use the forklift in that aisle."],
    "other": ["Visit our website for more.", "This message was sent automatically.", "Follow us for updates.",
              "Have a good weekend."],
}

SUBJECT = {
    "return": ["Return request", "RMA needed", "Goods to return", "Return and credit"],
    "purchase_order": ["PO approval request", "Purchase order for sign-off", "New order needed", "PO request"],
    "stuck_stock": ["Stock stuck", "Delivery held", "Backorder chase", "Goods not moving"],
    "error": ["Billing error", "Wrong amount charged", "EDI error", "Mis-shipment"],
    "hazard": ["URGENT safety issue", "Hazard in warehouse", "Safety incident", "Danger - please act now"],
    "other": ["Newsletter", "Out of office", "Webinar invitation", "Statement", "Notice"],
}

NAMES = ["Maria Lopez", "Dev Patel", "Sam O'Neill", "Chen Wei", "Aisha Khan", "Tom Becker", "Lena Novak", "Kofi Mensah"]
