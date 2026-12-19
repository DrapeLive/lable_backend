import ast

paths = [
    "apps/tally/gst.py",
    "apps/tally/services.py",
    "apps/tally/views.py",
    "apps/customers/serializers.py",
    "apps/customers/models.py",
    "apps/customers/migrations/0011_customer_gst_state.py",
    "apps/orders/models.py",
    "apps/orders/serializers.py",
    "apps/orders/views.py",
]
for p in paths:
    ast.parse(open(p, encoding="utf-8").read())
print("syntax ok")
