"use strict";
// Plain WebRTC against POST /api/offer, RTVI messages over one data channel. The token is kept in memory only.
(() => {
  const $ = (id) => document.getElementById(id);
  const statusEl = $("status"), logEl = $("log"), cardsEl = $("cards");
  let pc = null, dc = null, stream = null, pingTimer = null, pcId = null;
  const lines = {};

  const setStatus = (text, state) => { statusEl.textContent = text; statusEl.dataset.state = state; };
  const uid = () => Math.random().toString(36).slice(2, 10);
  const rtvi = (type, data) => dc && dc.readyState === "open" &&
    dc.send(JSON.stringify({ label: "rtvi-ai", type, id: uid(), data: data || {} }));

  if (location.hash.startsWith("#token=")) {
    $("token").value = decodeURIComponent(location.hash.slice(7));
    history.replaceState(null, "", location.pathname);
  }

  function addLine(role, text, final) {
    let el = lines[role];
    if (!el) {
      el = document.createElement("div");
      el.className = "line " + role;
      el.innerHTML = "<small></small><span></span>";
      el.firstChild.textContent = role === "user" ? "You" : "Nova";
      logEl.appendChild(el);
      lines[role] = el;
    }
    el.lastChild.textContent = text;
    el.classList.toggle("partial", !final);
    if (final) delete lines[role];
    logEl.scrollTop = logEl.scrollHeight;
  }

  function addCard(value) {
    const el = document.createElement("div");
    el.className = "card";
    const title = document.createElement("h2");
    title.textContent = (value && (value.title || value.name)) || "Card";
    const body = document.createElement("pre");
    body.textContent = JSON.stringify(value, null, 2);
    el.append(title, body);
    cardsEl.prepend(el);
    while (cardsEl.children.length > 5) cardsEl.lastChild.remove();
  }

  function onMessage(ev) {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    if (msg.label !== "rtvi-ai") return;
    if (msg.type === "bot-ready") setStatus("Connected", "on");
    else if (msg.type === "server-message" && msg.data) {
      const d = msg.data;
      if (d.type === "nova.caption") addLine(d.role, d.text, d.final);
      else if (d.type === "nova.event" && d.kind === "card") addCard(d.value);
      else if (d.type === "nova.state") setStatus(d.value === "idle" ? "Connected" : d.value, "on");
      else if (d.type === "nova.refused") setStatus("Nova is busy in the car", "busy");
    }
  }

  async function waitIce(conn) {
    if (conn.iceGatheringState === "complete") return;
    await new Promise((resolve) => {
      const done = () => { if (conn.iceGatheringState === "complete") { conn.removeEventListener("icegatheringstatechange", done); resolve(); } };
      conn.addEventListener("icegatheringstatechange", done);
      setTimeout(resolve, 2500);
    });
  }

  async function connect() {
    const token = $("token").value.trim();
    if (!token) { setStatus("Enter a token", "bad"); return; }
    $("go").disabled = true;
    setStatus("Connecting", "busy");
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
      pc = new RTCPeerConnection({ iceServers: [] });
      stream.getTracks().forEach((t) => pc.addTrack(t, stream));
      pc.ontrack = (ev) => { $("remote").srcObject = ev.streams[0]; };
      pc.onconnectionstatechange = () => {
        if (["failed", "closed", "disconnected"].includes(pc.connectionState)) teardown("Disconnected", "off");
      };
      dc = pc.createDataChannel("rtvi");
      dc.onmessage = onMessage;
      dc.onopen = () => {
        rtvi("client-ready", { version: "1.0.0", about: { library: "nova-test-page" } });
        pingTimer = setInterval(() => dc.readyState === "open" && dc.send("ping"), 1000);
      };
      await pc.setLocalDescription(await pc.createOffer());
      await waitIce(pc);
      const res = await fetch("/api/offer", {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: "Bearer " + token },
        body: JSON.stringify({ sdp: pc.localDescription.sdp, type: pc.localDescription.type }),
      });
      if (res.status === 401) throw new Error("Token refused or expired");
      if (res.status === 409) throw new Error("Another device is already connected");
      if (!res.ok) throw new Error("Server error " + res.status);
      const answer = await res.json();
      pcId = answer.pc_id;
      await pc.setRemoteDescription({ sdp: answer.sdp, type: answer.type });
      $("connect").hidden = true;
      $("live").hidden = false;
    } catch (err) {
      teardown(err.message || "Could not connect", "bad");
    }
  }

  function teardown(text, state) {
    clearInterval(pingTimer);
    if (dc) dc.close();
    if (pc) pc.close();
    if (stream) stream.getTracks().forEach((t) => t.stop());
    pc = dc = stream = null;
    pcId = null;
    $("go").disabled = false;
    $("connect").hidden = false;
    $("live").hidden = true;
    setStatus(text, state);
  }

  $("go").addEventListener("click", connect);
  $("stop").addEventListener("click", () => teardown("Not connected", "off"));
  $("say").addEventListener("submit", (ev) => {
    ev.preventDefault();
    const box = $("text"), text = box.value.trim();
    if (!text) return;
    rtvi("send-text", { content: text });
    box.value = "";
  });
})();
