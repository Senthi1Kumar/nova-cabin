"""Child process that runs HailoRT VLM generation in isolation.

The chip retains VLM weights in process-owned device RAM after release, so
running the VLM in a spawned worker process lets the parent unload it cleanly.
Pipe protocol:

  parent -> child: ("gen", prompt, frames, max_tokens) | ("stop",) | ("quit",)
  child -> parent: ("ready", frame_shape, frame_dtype) | ("tok", text) | ("done",) | ("error", text)
"""
from __future__ import annotations

import logging
from multiprocessing.connection import Connection

log = logging.getLogger("vision.vlm_worker")


def worker_main(conn: Connection, hef_path: str) -> None:
    vd = vlm = None
    try:
        from hailo_platform import VDevice
        from hailo_platform.genai import VLM

        params = VDevice.create_params()
        params.group_id = "SHARED"
        vd = VDevice(params)
        vlm = VLM(vd, hef_path)
        conn.send(("ready", tuple(int(x) for x in vlm.input_frame_shape()),
                   str(vlm.input_frame_format_type())))
    except BaseException as exc:  # noqa: BLE001
        conn.send(("error", f"{type(exc).__name__}: {exc}"))
        conn.close()
        return
    quit_requested = False
    try:
        while not quit_requested:
            try:
                msg = conn.recv()
            except EOFError:
                break
            if msg[0] == "quit":
                break
            if msg[0] != "gen":
                continue
            _, prompt, frames, max_tokens = msg
            try:
                with vlm.generate(prompt=prompt, frames=frames, temperature=0.1, seed=42,
                                  max_generated_tokens=max_tokens) as gen:
                    for chunk in gen:
                        conn.send(("tok", chunk))
                        if conn.poll():
                            nxt = conn.recv()
                            if nxt[0] == "quit":
                                quit_requested = True
                            break
            except Exception as exc:  # noqa: BLE001
                conn.send(("error", f"{type(exc).__name__}: {exc}"))
            finally:
                try:
                    vlm.clear_context()
                except Exception:
                    log.debug("vlm clear_context failed", exc_info=True)
                conn.send(("done",))
    finally:
        for obj, fn in ((vlm, "release"), (vd, "release")):
            if obj is None:
                continue
            try:
                getattr(obj, fn)()
            except Exception:
                log.debug("vlm release failed", exc_info=True)
        conn.close()
