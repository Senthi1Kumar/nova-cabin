"""The session server: LAN and same-device clients reach the car's brain over RTVI.

``auth`` signs and checks the connect token, ``session`` holds the per-connection pipeline and the admission
rules, ``app`` is the HTTP/WebSocket front door. Everything but ``app`` imports without FastAPI or aiortc.
"""
