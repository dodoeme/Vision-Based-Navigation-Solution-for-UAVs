// Live video over WebRTC and selecting a target by clicking in the video.
"use strict";

const previewToggle = el("webrtcEnabled"), previewVideo = el("webrtcVideo");
const selectionImage = el("selectionImage");
let previewPeer, previewRetry, previewDelay = 1000;
const noVideoButton = el("noVideoMode");
let changingVideoMode = false;
let videoModeConfirmedAt = -Infinity;   // see pollStatus() in index.html

// The no-video mode switches the video off for all viewers (when the link is too bad for it).
// Targets are then selected from a list instead.

noVideoButton.onclick = async () => {
  if (changingVideoMode || !status) return;
  const enabled = !status.no_video;
  const session = status.session;
  changingVideoMode = noVideoButton.disabled = true;
  el("noVideoResult").textContent = "Waiting for the observer…";
  if (enabled) closePreview();
  try {
    const response = await fetch("/settings/no-video", {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({session, no_video:enabled}), signal:AbortSignal.timeout(requestTimeoutMs)});
    if (!response.ok) throw Error(await response.text());
    if (status.session === session) {
      status.no_video = enabled;
      videoModeConfirmedAt = now();
    }
    el("noVideoResult").textContent = "";
  } catch (error) {
    el("noVideoResult").textContent = "Could not confirm the video mode. " + error.message;
  } finally {
    changingVideoMode = false;
    restartPreview();
    render();
  }
};

function releasePreview(id) {
  // keepalive: the request still goes out when the page is being closed
  fetch("/preview/close", {method:"POST", headers:{"Content-Type":"application/json"},
    body:JSON.stringify({id}), keepalive:true}).catch(() => {});
}

function closePreview() {
  clearTimeout(previewRetry);
  const peer = previewPeer;
  previewPeer = undefined;
  if (peer) {
    if (peer.frameCallback !== undefined) previewVideo.cancelVideoFrameCallback(peer.frameCallback);
    if (peer.pending) finishSelection(peer, {id:peer.pending.id, reason:"Connection closed before confirmation"});
    peer.cancel.abort();
    clearTimeout(peer.disconnectTimer);
    peer.pc?.close();
    if (peer.offered) releasePreview(peer.id);
  }
  previewVideo.srcObject = null;
  selectionImage.hidden = true;
  el("webrtcCoordinates").textContent = "";
}

function retryPreview(peer, reason) {
  if (previewPeer !== peer) return;
  closePreview();
  el("webrtcState").textContent = reason + " · retrying";
  previewRetry = setTimeout(openPreview, previewDelay);
  previewDelay = Math.min(8000, previewDelay * 2);
}

// Wait for the ICE candidates. We don't wait for all of them: as soon as the candidate from
// the Jetson's STUN server (srflx) is there, the offer can be sent.
function gatherPreviewIce(pc, signal) {
  if (pc.iceGatheringState === "complete") return Promise.resolve();
  return new Promise((resolve, reject) => {
    const finish = error => {
      clearTimeout(timer);
      pc.removeEventListener("icegatheringstatechange", changed);
      pc.removeEventListener("icecandidate", changed);
      signal.removeEventListener("abort", aborted);
      if (error) reject(error); else resolve();
    };
    const changed = event => {
      if (pc.iceGatheringState === "complete" || event?.candidate?.type === "srflx" ||
          /a=candidate:.* udp .* typ srflx/i.test(pc.localDescription?.sdp)) finish();
    };
    const aborted = () => finish(Error("Preview closed"));
    const timer = setTimeout(() => finish(/a=candidate:/i.test(pc.localDescription?.sdp)
      ? undefined : Error("ICE gathering timed out")), 10000);
    pc.addEventListener("icegatheringstatechange", changed);
    pc.addEventListener("icecandidate", changed);
    signal.addEventListener("abort", aborted, {once:true});
    if (signal.aborted) aborted(); else changed();
  });
}

function previewOfferSdp(sdp) {
  const lines = sdp.split("\r\n");
  // Remove the mDNS (.local) candidates from the offer when we have a numeric one from the STUN
  // server. GStreamer on the Jetson tries to resolve every .local name and that took seconds.
  const mappedUdp = /^a=candidate:\S+ 1 udp \d+ (?:\d{1,3}\.){3}\d{1,3} \d+ typ srflx\b/i;
  if (!lines.some(line => mappedUdp.test(line))) return sdp;
  const mdnsHost = /^a=candidate:\S+ \d+ \S+ \d+ \S+\.local\.? \d+ typ host\b/i;
  return lines.filter(line => !mdnsHost.test(line)).join("\r\n");
}

function displaySelectionFrames(peer) {
  if (!previewVideo.requestVideoFrameCallback) return;
  const context = selectionImage.getContext("2d");
  function display(at, frame) {
    if (peer !== previewPeer) return;
    // log when this frame arrived and when it was shown. With the RTP timestamp it can be
    // matched to the frame id in the Jetson's log.
    const page = time => Number.isFinite(time) ? time - laptopJoin : null;
    recordingEvent("preview_shown", {stream_id:peer.id, rtp_timestamp:frame.rtpTimestamp ?? null,
      received_ms:page(frame.receiveTime), expected_display_ms:page(frame.expectedDisplayTime),
      presented_frames:frame.presentedFrames, width:frame.width, height:frame.height}, frame.presentationTime);
    peer.rtpTimestamp = undefined;
    selectionImage.hidden = true;
    if (context && Number.isInteger(frame.rtpTimestamp) && frame.width && frame.height) {
      if (selectionImage.width !== frame.width) selectionImage.width = frame.width;
      if (selectionImage.height !== frame.height) selectionImage.height = frame.height;
      // Copy the frame to the canvas on top of the video. A click then refers to exactly this
      // picture (and its RTP timestamp), even if the video has moved on.
      context.drawImage(previewVideo, 0, 0, frame.width, frame.height);
      peer.rtpTimestamp = frame.rtpTimestamp;
      selectionImage.hidden = false;
    }
    peer.frameCallback = previewVideo.requestVideoFrameCallback(display);
  }
  peer.frameCallback = previewVideo.requestVideoFrameCallback(display);
}

function finishSelection(peer, reply) {
  const pending = peer.pending;
  if (!pending || reply.id !== pending.id) return;
  clearTimeout(pending.timer);
  peer.pending = null;
  const accepted = reply.accepted === true;
  let outcome = "unconfirmed";
  if (accepted) outcome = "accepted";
  else if (reply.accepted === false) outcome = "rejected";
  recordingEvent("action_response", {action:"select", transport:"webrtc", request_id:reply.id,
    stream_id:peer.id, displayed_frame_id:reply.frame_id, rtp_timestamp:pending.stamp,
    accepted:reply.accepted ?? null, outcome,
    selected_id:reply.selected_id, reason:reply.reason});
  el("phaseMessage").textContent = accepted ? "Selected track #" + reply.selected_id + " on frame " + reply.frame_id
    : reply.reason || "Selection unconfirmed";
}

function selectPreviewPoint(peer, x, y) {
  if (!peer || peer.channel?.readyState !== "open" || !Number.isInteger(peer.rtpTimestamp) ||
      selectionImage.hidden || !status || !Number.isInteger(status.phase.revision)) {
    el("phaseMessage").textContent = "Selection unavailable for this frame.";
    return;
  }
  if (peer.pending) return;
  const request = {action:"select", id:++peer.lastRequest, session:status.session, viewer:viewerId,
    revision:status.phase.revision, rtp_timestamp:peer.rtpTimestamp, x, y};
  recordingEvent("operator_action", {action:"select", transport:"webrtc", request_id:request.id,
    stream_id:peer.id, arguments:request});
  peer.pending = {id:request.id, stamp:request.rtp_timestamp};
  try {
    peer.channel.send(JSON.stringify(request));
    el("phaseMessage").textContent = "Waiting for selection confirmation…";
    peer.pending.timer = setTimeout(() => finishSelection(peer,
      {id:request.id, reason:"Selection confirmation timed out"}), requestTimeoutMs);
  } catch {
    finishSelection(peer, {id:request.id, reason:"Could not send selection"});
  }
}

async function openPreview() {
  if (!status || status.no_video || changingVideoMode || !previewToggle.checked || previewPeer) return;
  if (!window.RTCPeerConnection) { el("webrtcState").textContent = "WebRTC unavailable in this browser"; return; }
  const id = Array.from(crypto.getRandomValues(new Uint8Array(16)),
    byte => byte.toString(16).padStart(2, "0")).join("");
  const peer = {id, cancel:new AbortController(), lastRequest:0};
  previewPeer = peer;
  el("webrtcState").textContent = "Connecting";
  try {
    // the Jetson starts a small STUN server on its Tailscale address, so the video stays inside the VPN
    const requestSignal = () => AbortSignal.any([peer.cancel.signal, AbortSignal.timeout(16000)]);
    const ice = await fetch("/preview/ice", {cache:"no-store", signal:requestSignal()});
    if (previewPeer !== peer) return;
    if (!ice.ok) throw Error("Preview unavailable");
    const {url} = await ice.json();
    if (previewPeer !== peer) return;
    const pc = peer.pc = new RTCPeerConnection({iceServers:[{urls:url}]});
    const transceiver = pc.addTransceiver("video", {direction:"recvonly"});
    if (transceiver.setCodecPreferences) {
      const codecs = RTCRtpReceiver.getCapabilities("video").codecs;
      const h264 = codecs.filter(codec => codec.mimeType.toLowerCase() === "video/h264" &&
        codec.sdpFmtpLine?.includes("packetization-mode=1"));
      if (!h264.length) throw Error("H.264 unavailable");
      h264.sort((a,b) => Number(/profile-level-id=42e0/i.test(b.sdpFmtpLine)) -
        Number(/profile-level-id=42e0/i.test(a.sdpFmtpLine)));
      transceiver.setCodecPreferences([...h264, ...codecs.filter(codec => codec.mimeType.toLowerCase() === "video/rtx")]);
    }
    pc.ontrack = ({track}) => {
      if (previewPeer !== peer) return;
      previewVideo.srcObject = new MediaStream([track]);
      displaySelectionFrames(peer);
      track.onended = () => retryPreview(peer, "Stream ended");
    };
    pc.onconnectionstatechange = () => {
      if (previewPeer !== peer) return;
      const state = {connected:"restored", disconnected:"down", failed:"down"}[pc.connectionState];
      if (state) recordingConnection("video", state, "WebRTC " + pc.connectionState, peer.id);
      if (pc.connectionState === "failed") return retryPreview(peer, "Connection lost");
      if (pc.connectionState === "disconnected") {
        el("webrtcState").textContent = "Reconnecting";
        clearTimeout(peer.disconnectTimer);
        // Give it 5 s to recover by itself. After that restart the video, but only when the
        // status polling works again, otherwise the new offer would not get through either.
        const retryIfReachable = () => {
          if (previewPeer !== peer || pc.connectionState !== "disconnected") return;
          if (statusAt !== undefined && now() - statusAt < staleTime) retryPreview(peer, "Connection lost");
          else peer.disconnectTimer = setTimeout(retryIfReachable, 1000);
        };
        peer.disconnectTimer = setTimeout(retryIfReachable, 5000);
      } else if (pc.connectionState === "connected") {
        clearTimeout(peer.disconnectTimer);
        previewDelay = 1000;
        el("webrtcState").textContent = previewVideo.readyState >= 2 ? "Live" : "Waiting for video";
      }
    };
    const channel = peer.channel = pc.createDataChannel("selection");
    channel.onmessage = event => {
      if (previewPeer !== peer || typeof event.data !== "string") return;
      try { finishSelection(peer, JSON.parse(event.data)); } catch {}
    };
    channel.onclose = () => {
      if (previewPeer === peer && peer.pending)
        finishSelection(peer, {id:peer.pending.id, reason:"Selection channel closed before confirmation"});
    };
    await pc.setLocalDescription(await pc.createOffer());
    await gatherPreviewIce(pc, peer.cancel.signal);
    if (previewPeer !== peer) return;
    peer.offered = true;
    el("webrtcState").textContent = "Waiting for Jetson answer";
    const response = await fetch("/preview/offer", {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({id,sdp:previewOfferSdp(pc.localDescription.sdp)}), signal:requestSignal()});
    // the video was switched off while we waited: tell the Jetson to stop the sender it just started
    if (previewPeer !== peer) { releasePreview(id); return; }
    if (!response.ok) throw Error(response.status === 503 ? "Preview unavailable" : "Signaling HTTP " + response.status);
    const answer = await response.json();
    if (previewPeer !== peer) return;
    el("webrtcState").textContent = "Connecting media";
    await pc.setRemoteDescription({type:"answer", sdp:answer.sdp});
    if (previewPeer !== peer || pc.connectionState === "connected") return;
    peer.disconnectTimer = setTimeout(() => retryPreview(peer, "No media connection"), 15000);
  } catch (error) { retryPreview(peer, error.message); }
}

function restartPreview() {
  closePreview();
  previewDelay = 1000;
  const noVideo = status?.no_video === true;
  noVideoButton.setAttribute("aria-pressed", String(noVideo));
  noVideoButton.textContent = noVideo ? "Exit no-video mode" : "No-video mode";
  noVideoButton.disabled = changingVideoMode || !status;
  if (status) previewToggle.disabled = noVideo;
  const enabled = previewToggle.checked && !noVideo;
  el("previewFrame").hidden = el("previewCaption").hidden = !enabled;
  syncPreviewArchive();
  if (noVideo) el("webrtcState").textContent = "Off for all viewers";
  else if (enabled) openPreview();
  else el("webrtcState").textContent = "Off";
}

previewVideo.addEventListener("playing", () => {
  if (previewPeer && previewVideo.srcObject) el("webrtcState").textContent = "Live";
});
bindSelectionGestures(previewVideo, event => {
  const {videoWidth, videoHeight} = previewVideo;
  if (!(videoWidth && videoHeight)) return;
  const bounds = previewVideo.getBoundingClientRect();
  const scale = Math.min(bounds.width / videoWidth, bounds.height / videoHeight);
  const width = videoWidth * scale, height = videoHeight * scale;
  const x = (event.clientX - bounds.left - (bounds.width - width) / 2) / width;
  const y = (event.clientY - bounds.top - (bounds.height - height) / 2) / height;
  if (x >= 0 && x <= 1 && y >= 0 && y <= 1) {
    el("webrtcCoordinates").textContent = "x " + x.toFixed(2) + " · y " + y.toFixed(2);
    selectPreviewPoint(previewPeer, x, y);
  }
});
previewToggle.addEventListener("change", restartPreview);
window.addEventListener("pagehide", closePreview);
window.addEventListener("pageshow", event => { if (event.persisted) restartPreview(); });
restartPreview();
