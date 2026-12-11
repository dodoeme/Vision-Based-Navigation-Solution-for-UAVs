// Laptop side of the recording. It is only active when the page is opened through laptop_recorder.cjs
// (the url then has ?record=<key>). Every status reply, operator action and received video frame is
// sent to that local program, which writes them to disk. For other viewers all of this does nothing.
"use strict";
const laptopDiskKey = new URLSearchParams(location.search).get("record");
const laptopChannels = new Map();
let laptopRun, laptopJoin, laptopTab, laptopWriting, laptopStopped = false;
let headerRun, headerRequest, latestRunPoll = -Infinity;
let laptopRows = [], laptopBytes = 0, laptopDrops = 0, laptopDroppedEvents = 0, laptopWarning = "";
let laptopBatch = 0, pressureReport;
let stopConfirmed = false, writerFailed = false;
const recordingLabel = document.getElementById("recordingLabel");
let previewArchive, failedPreviewTrack, previewArchiveLabel;
if (laptopDiskKey) {
  laptopTab = sessionStorage.getItem("recordingTab") || crypto.randomUUID();
  sessionStorage.setItem("recordingTab", laptopTab);
  document.getElementById("recordingPanel").hidden = false;
  recordingLabel.textContent = "Waiting for an onboard recording.";
  previewArchiveLabel = document.createElement("span");
  recordingLabel.after(previewArchiveLabel);
  const toggle = document.getElementById("webrtcEnabled");
  toggle?.addEventListener("change", syncPreviewArchive);
  const video = document.getElementById("webrtcVideo");
  for (const event of ["loadedmetadata", "playing", "emptied"])
    video?.addEventListener(event, syncPreviewArchive);
  window.addEventListener("pagehide", stopPreviewArchive);
  window.addEventListener("pageshow", syncPreviewArchive);
}

function stopPreviewArchive() {
  const tap = previewArchive;
  previewArchive = undefined;
  if (!tap) return;
  tap.reader?.cancel().catch(() => {});
  tap.copy?.stop();
  tap.worker?.terminate();
}

function syncPreviewArchive() {
  if (!previewArchiveLabel) return;
  const video = document.getElementById("webrtcVideo");
  const enabled = document.getElementById("webrtcEnabled")?.checked && !status?.no_video;
  const track = enabled && video?.srcObject?.getVideoTracks()[0];
  if (previewArchive && previewArchive.track === track && laptopRun === previewArchive.run && !laptopStopped) return;
  stopPreviewArchive();
  if (!laptopRun || laptopStopped) { previewArchiveLabel.textContent = ""; return; }
  if (!track || track.readyState !== "live") {
    failedPreviewTrack = undefined;
    previewArchiveLabel.textContent = enabled ? " · Waiting for WebRTC video." : " · WebRTC video recording paused.";
    return;
  }
  if (track === failedPreviewTrack) return;
  // stream id + RTP timestamp are saved with every image, to find the matching
  // frame_packetized row in the Jetson's log later
  const tap = previewArchive = {track, run:laptopRun, stream:crypto.randomUUID(), sequence:0,
    connection:typeof previewPeer === "object" ? previewPeer?.id ?? null : null};
  function fail(error) {
    if (previewArchive !== tap) return;
    failedPreviewTrack = track;
    stopPreviewArchive();
    previewArchiveLabel.textContent = " · WebRTC video recording unavailable: " + error.message;
    recordingEvent("diagnostic", {source:"webrtc_recorder", severity:"error", reason:error.message});
  }
  async function readFrame() {
    try {
      const {done, value:frame} = await tap.reader.read();
      if (done || previewArchive !== tap) {
        frame?.close();
        if (previewArchive === tap) { stopPreviewArchive(); previewArchiveLabel.textContent = " · Waiting for WebRTC video."; }
        return;
      }
      tap.at = performance.now();
      let rtp = null;
      try { rtp = frame.metadata?.().rtpTimestamp ?? null; } catch {}
      tap.metadata = {stream_id:tap.stream, preview_seq:++tap.sequence, media_timestamp_us:frame.timestamp,
        width:frame.displayWidth, height:frame.displayHeight, webrtc_stream_id:tap.connection, rtp_timestamp:rtp};
      try { tap.worker.postMessage(frame, [frame]); }
      catch (error) { frame.close(); throw error; }
    } catch (error) { fail(error); }
  }
  try {
    tap.copy = track.clone();
    tap.reader = new MediaStreamTrackProcessor({track:tap.copy, maxBufferSize:1}).readable.getReader();
    tap.worker = new Worker("/_laptop/preview-jpeg.js");
    tap.worker.onerror = fail;
    tap.worker.onmessage = ({data}) => {
      if (previewArchive !== tap) return;
      if (data.error) { fail(Error(data.error)); return; }
      recordingEvent("preview_frame", tap.metadata, tap.at, data.jpeg);
      if (tap.sequence === 1) previewArchiveLabel.textContent = " · Recording WebRTC video.";
      readFrame();
    };
    previewArchiveLabel.textContent = " · Waiting for first WebRTC frame.";
    readFrame();
  } catch (error) { fail(error); }
}

function recordingEvent(event, fields = {}, at = performance.now(), jpeg) {
  if (!laptopDiskKey || !laptopRun || laptopStopped) return;
  // The queue has a limit (384 rows / 12 MB with images, 508 rows without). When the disk is too
  // slow, images and rows are dropped and counted instead of slowing down the page.
  let dropped = false;
  if (jpeg && (laptopBytes + jpeg.size > 12 * 1024 * 1024 || laptopRows.length >= 384)) {
    laptopDrops++; jpeg = undefined; dropped = true;
  }
  const critical = event === "viewer_joined" || event === "recording_stopped";
  if (!critical && laptopRows.length >= 508) {
    laptopDroppedEvents++; dropped = true;
  } else {
    const row = {...fields, event, run_id:laptopRun, viewer_id:viewerId, t_ms:at - laptopJoin};
    laptopRows.push({row, jpeg});
    if (jpeg) laptopBytes += jpeg.size;
  }
  if (dropped) {
    laptopWarning = "Laptop writer queue full. Dropped " + laptopDrops + " images and " + laptopDroppedEvents + " log entries.";
    if (!pressureReport) {
      pressureReport = {event:"diagnostic", source:"writer", severity:"warning", run_id:laptopRun,
        viewer_id:viewerId, t_ms:at - laptopJoin};
      laptopRows.push({row:pressureReport});
    }
    Object.assign(pressureReport, {reason:laptopWarning, image_drops:laptopDrops, log_drops:laptopDroppedEvents});
  }
  if (!laptopWriting) laptopWriting = flushLaptopRows().finally(() => { laptopWriting = undefined; });
}

async function flushLaptopRows() {
  // wait one tick, so rows that are logged right after each other go into the same batch
  await new Promise(resolve => setTimeout(resolve, 0));
  while (laptopRows.length) {
    // recording_stopped closes the files, so it always starts a batch of its own
    const stop = laptopRows.findIndex(op => op.row.event === "recording_stopped");
    const batch = laptopRows.splice(0, stop < 0 ? laptopRows.length : Math.max(stop, 1));
    laptopBytes -= batch.reduce((count, op) => count + (op.jpeg?.size || 0), 0);
    if (batch.some(op => op.row === pressureReport)) pressureReport = undefined;
    const records = batch.map(({row, jpeg}) => ({...row, jpeg_bytes:jpeg?.size || 0}));
    const id = ++laptopBatch;
    const metadata = new TextEncoder().encode(JSON.stringify({tab:laptopTab, records}));
    const length = new Uint8Array(4);
    new DataView(length.buffer).setUint32(0, metadata.length);
    const body = new Blob([length, metadata, ...batch.filter(op => op.jpeg).map(op => op.jpeg)]);
    try {
      const sent = performance.now();
      const response = await fetch("/_laptop/write", {method:"POST", body,
        headers:{"X-Recorder-Key":laptopDiskKey, "X-Page-Sent-Ms":String(sent),
          "X-Writer-Batch":String(id), "Content-Type":"application/octet-stream"},
        signal:AbortSignal.timeout(15000)});
      if (!response.ok) throw Error(await response.text());
      const reply = await response.text();
      const received = performance.now();
      const result = JSON.parse(reply);
      if (result.closed && batch[0].row.reason === "operator stopped laptop recording") stopConfirmed = true;
      if (result.saved) {
        const first = batch.find(op => op.jpeg).row;
        laptopRows.unshift({row:{event:"writer_clock_sample", run_id:first.run_id, viewer_id:viewerId,
          t_ms:received - result.join_ms, writer_batch:id, page_send_ms:sent - result.join_ms,
          writer_rx_ms:result.rx_ms, writer_reply_ms:result.reply_ms}});
      }
      recordingLabel.textContent = result.directory;
    } catch (error) {
      // no retry here: if only the reply got lost the batch is already on disk and would be saved twice
      laptopWarning = "Laptop recording stopped. " + error.message;
      writerFailed = true;
      recordingLabel.textContent = laptopWarning;
      laptopStopped = true;
      syncPreviewArchive();
      laptopRows = []; laptopBytes = 0;
      document.getElementById("stopRecording").disabled = true;
      return;
    }
  }
}

function observeRecording(header, at) {
  if (!laptopDiskKey || laptopStopped || header?.run_id === laptopRun) return;
  if (laptopRun) recordingEvent("recording_stopped", {reason:"onboard run changed",
    image_drops:laptopDrops, log_drops:laptopDroppedEvents}, at);
  laptopRun = header?.run_id;
  stopPreviewArchive();
  laptopChannels.clear();
  if (!laptopRun) {
    recordingLabel.textContent = "Waiting for an onboard recording.";
    previewArchiveLabel.textContent = "";
    document.getElementById("stopRecording").disabled = true;
    return;
  }
  laptopJoin = at;
  laptopDrops = laptopDroppedEvents = 0; pressureReport = undefined; laptopWarning = "";
  recordingEvent("viewer_joined", {join_monotonic_ms:at,
    join_utc:new Date(performance.timeOrigin + at).toISOString(), browser_time_origin_ms:performance.timeOrigin,
    browser:navigator.userAgent, video_source:"webrtc", header}, at);
  document.getElementById("stopRecording").disabled = false;
  syncPreviewArchive();
}

function recordingConnection(channel, state, reason, stream_id) {
  if (!laptopRun || (channel === "status" && laptopChannels.get(channel) === state)) return;
  laptopChannels.set(channel, state);
  recordingEvent("connection_changed", {channel, state, reason, ...(stream_id ? {stream_id} : {})});
}

async function fetchRunHeader(run) {
  const response = await fetch("/recording/header/" + encodeURIComponent(run),
    {cache:"force-cache", signal:AbortSignal.timeout(requestTimeoutMs)});
  if (!response.ok) throw Error("HTTP " + response.status);
  const header = await response.json();
  if (header.run_id !== run) throw Error("Unexpected recording run ID");
  return header;
}

async function recordStatus(data, headers, sent, received) {
  if (!laptopDiskKey || laptopStopped) return;
  const run = data.recording?.run_id;
  if (run !== headerRun) {
    // replies can arrive out of order (e.g. around a restart of the Jetson), ignore the older one
    if (sent < latestRunPoll) return;
    observeRecording(undefined, received);
    headerRun = run;
    headerRequest = undefined;
  }
  latestRunPoll = Math.max(latestRunPoll, sent);
  if (!run) return;
  if (laptopRun !== run) {
    const request = headerRequest ||= fetchRunHeader(run);
    try {
      const header = await request;
      if (request !== headerRequest || laptopStopped) return;
      observeRecording(header, received);
    } catch (error) {
      if (request === headerRequest) {
        headerRequest = undefined;  // A later status poll retries the join.
        recordingLabel.textContent = "Waiting for recording header. " + error.message;
      }
      return;
    }
  }
  const serverTime = key => headers.has(key) ? Number(headers.get(key)) : null;
  recordingEvent("status_sample", {laptop_send_ms:sent - laptopJoin, laptop_reply_rx_ms:received - laptopJoin,
    jetson_request_rx_ms:serverTime("X-Jetson-Request-Rx-Ms"),
    jetson_reply_start_ms:serverTime("X-Jetson-Reply-Start-Ms"), snapshot:data}, received);
  recordingConnection("status", "restored", "complete status response");
}

async function readDashboardStatus(path, signal = AbortSignal.timeout(requestTimeoutMs)) {
  const sent = performance.now();
  const response = await fetch(path, {cache:"no-store", signal});
  if (!response.ok) throw Error("Status HTTP " + response.status);
  const body = await response.arrayBuffer();
  const received = performance.now();
  const data = JSON.parse(new TextDecoder().decode(body));
  // not awaited, the dashboard should not wait for the recording
  void recordStatus(data, response.headers, sent, received);
  return data;
}

document.getElementById("stopRecording").onclick = async event => {
  event.target.disabled = true;
  recordingEvent("recording_stopped", {reason:"operator stopped laptop recording",
    image_drops:laptopDrops, log_drops:laptopDroppedEvents});
  laptopStopped = true;
  syncPreviewArchive();
  await laptopWriting;
  if (writerFailed) return;
  if (stopConfirmed) {
    recordingLabel.textContent = "Laptop recording stopped. " + (laptopDrops || laptopDroppedEvents ?
      "Dropped "+laptopDrops+" images and "+laptopDroppedEvents+" log entries. " : "") + "Files are closed.";
  } else {
    laptopWarning = recordingLabel.textContent = "Laptop recording stopped without confirmation from the disk writer.";
  }
};
