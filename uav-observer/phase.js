// Controls below the video: selection, panorama scan, saved cards and the distance calibration.
// Uses status, el(), render() etc. from index.html and recordingEvent() from recorder.js.
"use strict";

// Send one operator action to the Jetson. Returns true if it was accepted.
async function sendAction(action, values = {}) {
  if (!status) return false;
  const request = {session:status.session, revision:status.phase.revision, action,
    viewer:viewerId, observed_at:status.server_time, ...values};
  if (status.recording?.active) request.viewer_id = viewerId;
  recordingEvent("operator_action", {action, arguments:values, displayed_frame_id:values.frame_id});
  let acknowledged = false, sent = false, responseCode;
  try {
    const scanDeadline = action === "turn" ? AbortSignal.timeout(15000) : undefined;
    if (status.phase.panorama_ready && ["turn", "card"].includes(action)) {
      // These two turn the aircraft. The status on screen can be a few seconds old,
      // so get a new one first and stop if something changed.
      const fresh = await readDashboardStatus("/status?viewer=" + viewerId, scanDeadline);
      if (fresh.session !== request.session || fresh.phase.revision !== request.revision)
        throw Error("Controls changed. Check the current state.");
      request.observed_at = fresh.server_time;
    }
    sent = true;
    const response = await fetch("/phase/action", {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify(request), signal:scanDeadline ?? AbortSignal.timeout(requestTimeoutMs)});
    responseCode = response.status;
    if (!response.ok) throw Error(await response.text());
    acknowledged = true;
    recordingEvent("action_response", {action, outcome:"accepted", accepted:true, http_status:response.status});
    // show the new state right away instead of waiting for the next poll
    const latest = await readDashboardStatus("/status");
    if (latest.session !== request.session) throw Error("Observer restarted");
    if (status.session === latest.session && latest.phase.revision >= status.phase.revision) {
      status.phase = latest.phase;
      renderPhase(false);
    }
    el("phaseMessage").textContent = "";
    return true;
  } catch (error) {
    if (!acknowledged) {
      recordingEvent("action_response", {action, accepted:responseCode >= 400 ? false : null,
        outcome:responseOutcome(sent, responseCode, error), http_status:responseCode, reason:error.message});
    }
    el("phaseMessage").textContent = error.message;
    return false;
  }
}

// The row of saved cards. Rebuilt only when something changed, otherwise the thumbnails flicker.
let cardListKey = "";
function renderCards(phase, stale) {
  const ids = phase.cards.map(card => card.id);
  const key = [status.session, phase.action, stale, phase.panorama_ready, ...ids].join("/");
  if (key === cardListKey) return;
  cardListKey = key;
  el("phaseCards").replaceChildren();
  for (const card of phase.cards) {
    const button = document.createElement("button"), thumb = new Image();
    const label = card.heading_deg.toFixed(1) + "°";
    thumb.src = "/cards/" + status.session + "/" + card.id;
    thumb.alt = "";
    button.append(thumb, "#" + card.id + " · " + label);
    button.disabled = stale || !["standby","panorama","returning"].includes(phase.action);
    button.onclick = async () => {
      if (await sendAction("card", {id:card.id})) {
        el("reviewImage").src = thumb.src;
        el("reviewLabel").textContent = "Saved frame " + card.frame_id + " · " + label;
        el("review").hidden = false;
      }
    };
    el("phaseCards").append(button);
  }
}

let calibrationPending = false;   // a calibration request is on its way
let calibrationTargetKey = "";

function distanceText(phase, stale) {
  if (stale) return "Estimated distance unavailable · waiting for the observer";
  if (phase.distance_clipped) return "Estimated distance unavailable · keep the full box inside the image";
  if (Number.isFinite(phase.distance_m)) return "Estimated distance " + phase.distance_m.toFixed(1) + " m";
  const visible = phase.live?.boxes.some(box => box.track_id === phase.selected);
  if (visible && phase.calibration?.calibrated === false)
    return "Estimated distance unavailable · uncalibrated for this class or image size";
  return "Estimated distance unavailable";
}

// Track buttons for the no-video mode. The buttons are only rebuilt when the list of tracks
// changes, otherwise a click could get lost between two status updates.
let calibrationTrackKeys = "";
function renderCalibrationTracks(tracks, blocked, selected) {
  const list = el("calibrationTracks");
  const keys = tracks.map(box => box.label + "#" + box.track_id).join(",");
  if (keys !== calibrationTrackKeys) {
    calibrationTrackKeys = keys;
    const buttons = [];
    for (const box of tracks) {
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.track = box.track_id;
      button.textContent = "Select " + box.label + " #" + box.track_id;
      button.onclick = () => calibrationAction("select", {track_id:box.track_id, frame_id:status.phase.live?.frame_id});
      buttons.push(button);
    }
    list.replaceChildren(...buttons);
  }
  for (const button of list.children) {
    const track = Number(button.dataset.track);
    button.disabled = blocked || selected === track;
    button.setAttribute("aria-pressed", String(selected === track));
  }
}

function renderCalibration(phase, stale) {
  const calibration = phase.calibration;
  const active = calibration.active;
  const noVideo = status.no_video === true;
  el("noVideoTracks").hidden = !noVideo;
  if (noVideo) {
    let tracks = [];
    if (!stale && phase.live)
      tracks = phase.live.boxes.filter(box => ["person", "car"].includes(box.label) && box.track_id != null);
    if (stale || !phase.live) el("visiblePeople").textContent = "Waiting for fresh detections.";
    else el("visiblePeople").textContent = "Visible tracks: " +
      (tracks.map(box => box.label + " #" + box.track_id).join(", ") || "none");
    // selecting is possible in the same states in which the Jetson accepts a click in the video
    let blocked = stale || calibrationPending;
    if (active) blocked = blocked || calibration.capturing;
    else blocked = blocked || !["standby", "panorama", "returning"].includes(phase.action);
    renderCalibrationTracks(tracks, blocked, phase.selected);
    el("calibrationTracks").hidden = false;
  }
  el("enterCalibration").hidden = active;
  el("enterCalibration").disabled = stale || calibrationPending || !["standby", "seeking"].includes(phase.action);
  el("calibrationPanel").hidden = !active;
  el("observationControls").hidden = el("guidedPlan").hidden = active;
  el("phaseCards").hidden = active;
  // empty the distance field when another target is selected
  const targetKey = active ? status.session + "/" + phase.selected : "";
  if (calibrationTargetKey !== targetKey) {
    el("knownDistance").value = "";
    calibrationTargetKey = targetKey;
  }
  if (!active) return;

  const box = phase.live?.boxes.find(box => phase.selected != null && box.track_id === phase.selected);
  const ready = Boolean(box) && !phase.distance_clipped && !stale && !calibration.capturing && !calibrationPending;
  const known = el("knownDistance").valueAsNumber;
  el("review").hidden = true;

  let target;
  if (phase.selected == null)
    target = noVideo ? "Select a visible person or car track below." : "Select a tracked box in the live image.";
  else if (box) target = "Selected " + box.label + " #" + box.track_id;
  else target = "Track #" + phase.selected + " is missing.";
  el("calibrationTarget").textContent = target;

  const estimate = el("calibrationEstimate");
  estimate.hidden = phase.selected == null || (!box && !stale);
  estimate.textContent = estimate.hidden ? "" : distanceText(phase, stale);
  el("knownDistance").disabled = !ready;
  el("calibrate").disabled = !ready || !Number.isFinite(known) || known <= 0;
  el("exitCalibration").disabled = stale || calibrationPending;
  let guard = "";
  if (!calibration.disarmed) guard = calibration.guard_message;
  else if (calibration.bench) guard = "Bench mode: no Pixhawk connected, capture allowed without a disarmed heartbeat.";
  el("calibrationGuard").textContent = guard;
  let progress = calibration.message || "";
  if (calibration.capturing) progress = "Capturing " + calibration.count + "/" + calibration.required + " frames";
  if (el("calibrationProgress").textContent !== progress) el("calibrationProgress").textContent = progress;
}

// Like sendAction, but only one calibration request at a time.
async function calibrationAction(action, values) {
  if (calibrationPending || !status || now() - statusAt >= staleTime) return;
  calibrationPending = true;
  render();
  try {
    await sendAction(action, values);
  } finally {
    calibrationPending = false;
    render();
  }
}

function cardResult(sample) {
  if (sample.outcome === "saved") return "Card saved";
  if (sample.outcome === "empty") return "Card not saved: no detections";
  if (sample.reason === "Heading unavailable") return "Card not saved: no Pixhawk heading";
  return "Card not saved: " + (sample.reason || sample.outcome);
}

// Called from render() in index.html for every new status. "phase" is what the Jetson calls the session state.
function renderPhase(stale) {
  const phase = status.phase;
  document.body.classList.add("phase");
  el("phaseControls").hidden = el("phaseCards").hidden = false;
  el("turnInputs").hidden = false;
  document.querySelector("legend").textContent = "GUIDED panorama";

  const parts = [phase.action, phase.scan_message];
  if (!phase.panorama_ready) parts.push(phase.handover_readiness || "Waiting for pilot handover");
  el("actionState").textContent = parts.filter(Boolean).join(" · ");
  let track = "";
  if (phase.selected != null) {
    track = " · track #" + phase.selected + (phase.misses ? " · detection missing" : "") +
      " · " + distanceText(phase, stale);
  }
  el("trackState").textContent = track;

  const standby = phase.action === "standby";
  const scanning = ["panorama","returning"].includes(phase.action);
  el("stopSeeking").disabled = stale || phase.selected == null;
  el("sampleView").disabled = stale || !standby;
  el("turn").disabled = el("step").disabled = el("period").disabled = stale || !standby || !phase.panorama_ready;
  el("cancelTurn").disabled = stale || !scanning;
  el("clearViews").disabled = stale || !standby || !phase.cards.length;

  // status line: detector state, number of cards, result of the last sample, missed scan headings
  let line = phase.error || (phase.live ? "Detector ready" : "Waiting for a fresh result");
  line += " · " + phase.cards.length + (phase.cards.length === 1 ? " card" : " cards");
  const sample = phase.samples.at(-1);
  if (sample) line += " · " + cardResult(sample);
  const missed = phase.samples.filter(s => Number.isFinite(s.target_deg) && s.outcome === "missed");
  if (missed.length) line += " · Missed headings " + missed.map(s => s.target_deg.toFixed(1) + "°").join(", ");
  el("sampleState").textContent = line;

  // the big picture of the card the aircraft is turning back to
  const review = phase.cards.find(card => card.id === phase.review_id);
  if (review && !phase.calibration?.active) {
    const path = "/cards/" + status.session + "/" + review.id;
    if (el("reviewImage").getAttribute("src") !== path) el("reviewImage").src = path;
    el("reviewLabel").textContent = "Saved frame " + review.frame_id + " · " + review.heading_deg.toFixed(1) + "°";
    el("review").hidden = false;
  }
  renderCards(phase, stale);
  renderCalibration(phase, stale);
}

el("enterCalibration").onclick = () => calibrationAction("calibration_enter");
el("exitCalibration").onclick = () => calibrationAction("calibration_exit");
el("knownDistance").oninput = () => renderCalibration(status.phase, now() - statusAt >= staleTime);
el("calibrationForm").onsubmit = event => {
  event.preventDefault();
  if (!el("calibrate").disabled)
    calibrationAction("calibration_capture", {distance_m:el("knownDistance").valueAsNumber});
};

el("turn").onclick = () => sendAction("turn", {step:el("step").valueAsNumber, period:el("period").valueAsNumber});
el("cancelTurn").onclick = () => sendAction("cancel");
el("stopSeeking").onclick = () => sendAction("stop");
el("sampleView").onclick = () => sendAction("sample");
el("clearViews").onclick = async () => {
  if (await sendAction("clear")) el("review").hidden = true;
};

// Clicks on the video. In calibration the selection happens already on pointerdown, otherwise on click.
// preview.js calls this with the function that does the actual selection.
function bindSelectionGestures(element, onPoint) {
  let pressedInCalibration = false;
  element.addEventListener("pointerdown", event => {
    if (!event.isPrimary || event.button !== 0) return;
    const calibration = status?.phase?.calibration;
    pressedInCalibration = Boolean(calibration?.active) || calibrationPending;
    if (calibration?.active && !calibrationPending && !calibration.capturing) onPoint(event);
  });
  element.addEventListener("click", event => {
    // don't select twice if the calibration ended between pointerdown and click
    if (!pressedInCalibration && !status?.phase?.calibration?.active && !calibrationPending) onPoint(event);
  });
}
