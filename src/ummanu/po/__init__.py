"""The product owner head: its service, sessions, turns, input queue and workspace."""

# Names the PO session in the environment of each of its turns, so `sprint create` inside a turn records
# the session that opened the sprint without the head passing it.
PO_SESSION_ENV = "UMMANU_PO_SESSION"
# Names the request id of the input the turn answers, so `task create --role po` records where a
# delegated card came from (`board/po_origin.py`). Unset when the id is unknown.
PO_REQUEST_ENV = "UMMANU_PO_REQUEST"
