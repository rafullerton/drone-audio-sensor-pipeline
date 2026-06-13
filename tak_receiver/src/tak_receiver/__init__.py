"""TAK CoT test receiver — a tiny asyncio TCP server that accepts newline-
delimited CoT XML from tak_publisher (sink=tak), parses each event, and pushes
it to a Redis stream so the admin "TAK" tab can display received CoT. This is a
TEST/diagnostic receiver, NOT a real TAK server (no relay, no EUD management).
"""
