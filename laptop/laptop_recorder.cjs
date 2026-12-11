// Recorder on the operator's laptop. Start it with:  node laptop_recorder.cjs [output folder]
// It is a small local proxy in front of the observer's dashboard (which is reached through an SSH
// port forward). The dashboard page sends its log rows and the received video frames back to
// /_laptop/write and they are written to disk here. Everything else is passed on to the Jetson.
"use strict";
const http = require("node:http");
const fs = require("node:fs/promises");
const path = require("node:path");
const {randomUUID} = require("node:crypto");

const statusColumns = [
  "run_id", "viewer_id", "laptop_send_ms", "jetson_request_rx_ms", "jetson_reply_start_ms",
  "laptop_reply_rx_ms", "jetson_snapshot_ms", "cpu_temp_c", "camera_error", "telemetry_error", "phase_error",
  "app_state", "selected_id", "desired_distance_m", "distance_deadband_m", "snapshot_frame_id", "snapshot_range_m",
  "flight_mode", "armed", "sending", "critical", "rc_failsafe", "position_unhealthy", "battery_low", "rc_link",
  "gps_lat_deg", "gps_lon_deg", "filtered_lat_deg", "filtered_lon_deg", "alt_home_m", "guided_alt_m", "climb_m_s",
  "ground_speed_m_s", "heading_deg", "roll_deg", "pitch_deg", "distance_home_m", "airborne_s", "gps_fix",
  "satellites", "voltage_v", "current_a", "charge_pct", "reported_vx_m_s", "reported_yaw_rate_deg_s",
  "freshness_json", "status_json",
];

// One line of status.csv from a status_sample row. The most used values get their own column,
// the complete status is kept as JSON in the last column.
function statusLine(row) {
  const snapshot = row.snapshot;
  const telemetry = snapshot.telemetry || {};
  const phase = snapshot.phase || {};
  const plan = snapshot.guided_plan || {};

  // how old the data was when the Jetson made the status
  const freshness = {};
  for (const name in telemetry) {
    if (name.endsWith("_age_s")) freshness[name] = telemetry[name];
  }
  if (telemetry.position_received_at != null) {
    freshness.position_received_jetson_monotonic_s = telemetry.position_received_at;
  }
  if (snapshot.camera?.age_s != null) freshness.camera_age_s = snapshot.camera.age_s;

  // columns that have the same name as a telemetry value or a field of the row are filled from there
  const values = {
    ...telemetry,
    ...row,
    jetson_snapshot_ms: snapshot.recording?.snapshot_ms,
    cpu_temp_c: snapshot.cpu_temp_c,
    camera_error: snapshot.camera?.error,
    telemetry_error: telemetry.error,
    phase_error: phase.error,
    app_state: phase.action,
    selected_id: phase.selected,
    desired_distance_m: plan.standoff_m,
    distance_deadband_m: plan.distance_deadzone_m,
    snapshot_frame_id: phase.live?.frame_id,
    snapshot_range_m: phase.distance_m,
    flight_mode: telemetry.mode,
    gps_lat_deg: telemetry.lat_deg,
    gps_lon_deg: telemetry.lon_deg,
    filtered_lat_deg: telemetry.position_deg?.[0],
    filtered_lon_deg: telemetry.position_deg?.[1],
    reported_vx_m_s: telemetry.vx_m_s,
    reported_yaw_rate_deg_s: telemetry.yaw_rate_deg_s,
    freshness_json: JSON.stringify(freshness),
    status_json: JSON.stringify(snapshot),
  };

  const cells = [];
  for (const column of statusColumns) {
    let cell = String(values[column] ?? "");
    // CSV quoting
    if (/[",\n\r]/.test(cell)) cell = '"' + cell.replaceAll('"', '""') + '"';
    cells.push(cell);
  }
  return cells.join(",") + "\n";
}

// the run id becomes a folder name, so only allow harmless characters
function safeRun(id) {
  return typeof id === "string" && /^[a-z0-9][a-z0-9_-]{0,127}$/i.test(id);
}

// The three files of one run: events.jsonl, status.csv and received.mjpg (all JPEGs appended).
class LaptopFiles {
  constructor(root) {
    this.root = path.resolve(root);
    this.clocks = new Map();   // viewer id -> page time when it joined the run
  }

  async close() {
    for (const file of [this.events, this.images, this.status]) {
      if (file) await file.close();
    }
    this.events = this.images = this.status = this.run = undefined;
  }

  // Check that an existing folder really belongs to this run and can be continued.
  async checkExisting(files, runId) {
    const expected = ["events.jsonl", "status.csv", "received.mjpg"];
    if (files.length !== 3 || !expected.every(name => files.includes(name)))
      throw Error("Existing laptop directory does not contain the expected three recording files.");
    const old = await fs.open(path.join(this.directory, "events.jsonl"), "r");
    try {
      // the first line has to be the viewer_joined row of the same run
      const first = Buffer.alloc(128 * 1024);
      const {bytesRead} = await old.read(first, 0, first.length, 0);
      const newline = first.subarray(0, bytesRead).indexOf(10);
      const join = newline >= 0 && JSON.parse(first.subarray(0, newline).toString());
      if (join?.event !== "viewer_joined" || join.run_id !== runId) throw Error("Existing run header differs.");
      // and the file has to end with a complete line
      const last = Buffer.alloc(1);
      await old.read(last, 0, 1, (await old.stat()).size - 1);
      if (last[0] !== 10) throw Error("Existing event log ends mid-line. Preserve it and use another output root.");
    } finally {
      await old.close();
    }
  }

  // Called for a viewer_joined row: opens (or continues) the files of that run.
  async open(row) {
    if (!safeRun(row.run_id) || row.header?.run_id !== row.run_id ||
        !Number.isFinite(row.join_monotonic_ms) || !Number.isFinite(row.browser_time_origin_ms))
      throw Error("Invalid recording header or run ID.");
    if (this.run !== row.run_id) {
      await this.close();
      this.directory = path.join(this.root, row.run_id, "laptop");
      await fs.mkdir(this.directory, {recursive:true});
      const files = await fs.readdir(this.directory);
      if (files.length) await this.checkExisting(files, row.run_id);
      this.events = await fs.open(path.join(this.directory, "events.jsonl"), "a");
      this.images = await fs.open(path.join(this.directory, "received.mjpg"), "a");
      this.status = await fs.open(path.join(this.directory, "status.csv"), "a");
      this.offset = (await this.images.stat()).size;
      if (!files.length) await this.status.writeFile(statusColumns.join(",") + "\n");
      this.run = row.run_id;
      this.clocks.clear();
    }
    this.clocks.set(row.viewer_id, row.join_monotonic_ms);
  }

  // One batch from the page: 4 bytes length, JSON {tab, records}, then the JPEGs of the records in order.
  async batch(buffer, batchID, pageSent, rx) {
    const n = buffer.readUInt32BE(0), start = 4 + n;
    if (n > 8*1024*1024 || start > buffer.length) throw Error("Invalid local recording metadata.");
    const {tab, records} = JSON.parse(buffer.toString("utf8", 4, start));
    if (!tab || !Array.isArray(records) || !records.length || records.length > 520 ||
        !Number.isSafeInteger(batchID) || !Number.isFinite(pageSent)) throw Error("Invalid recording batch.");
    // only one browser tab may write. Another tab can take over when this one was silent for 6 s.
    if (this.tab && tab !== this.tab && performance.now() - this.lastWrite < 6000)
      throw Error("A different operator tab is writing this recording.");
    if (this.tab !== tab && records[0].event !== "viewer_joined") throw Error("Recording page must rejoin.");
    if (this.failure) throw Error(this.failure);
    this.tab = tab;
    this.lastWrite = performance.now();

    let pos = start, join, savedCount = 0;
    for (const {jpeg_bytes, ...row} of records) {
      const hasJpeg = jpeg_bytes > 0;
      if (!Number.isSafeInteger(jpeg_bytes) || jpeg_bytes < 0 || pos + jpeg_bytes > buffer.length)
        throw Error("Invalid recording row.");
      if (hasJpeg && (row.event !== "preview_frame" || !row.stream_id ||
          !Number.isSafeInteger(row.preview_seq) || row.preview_seq < 1))
        throw Error("Invalid recording row.");
      if (!Number.isFinite(row.t_ms) || !row.viewer_id) throw Error("Invalid recording row.");
      try {
        if (row.event === "viewer_joined") await this.open(row);
        join = this.clocks.get(row.viewer_id);
        if (row.run_id !== this.run || join === undefined) throw Error("Recording page has no matching run or join.");
        if (row.event === "status_sample") {
          await this.status.writeFile(statusLine(row));
        } else {
          await this.events.writeFile(JSON.stringify(row) + "\n");
        }
        if (hasJpeg) {
          const offset = this.offset;
          await this.images.writeFile(buffer.subarray(pos, pos + jpeg_bytes));
          const appended = performance.now();
          // where the picture is in received.mjpg, and when it was written (in page time)
          const saved = {event:"preview_image_saved", run_id:row.run_id, viewer_id:row.viewer_id,
            t_ms:pageSent - join + (appended - rx), writer_append_ms:appended, writer_batch:batchID,
            stream_id:row.stream_id, preview_seq:row.preview_seq, offset, bytes:jpeg_bytes};
          this.offset += jpeg_bytes;
          savedCount++;
          await this.events.writeFile(JSON.stringify(saved) + "\n");
        }
        if (row.event === "recording_stopped") {
          await this.close();
          this.tab = undefined;
        }
      } catch (error) {
        // after a write error nothing more is accepted (this.failure), the page shows the message
        this.failure = "Laptop writer: " + error.message;
        if (this.events) {
          const diagnostic = {event:"diagnostic", run_id:row.run_id, viewer_id:row.viewer_id, frame_id:row.frame_id,
            t_ms:pageSent - (join ?? pageSent) + (performance.now() - rx),
            source:"writer", severity:"error", reason:this.failure};
          // this can fail too (disk full), nothing more we can do then
          await this.events.writeFile(JSON.stringify(diagnostic) + "\n").catch(() => {});
        }
        throw Error(this.failure);
      }
      pos += jpeg_bytes;
    }
    if (pos !== buffer.length) throw Error("Unexpected trailing bytes in recording batch.");
    this.lastWrite = performance.now();
    return {directory:this.directory, saved:savedCount, closed:!this.run, join_ms:join,
      rx_ms:rx, reply_ms:performance.now()};
  }
}

async function start(root, upstream = "http://127.0.0.1:18082", port = 18085) {
  const target = new URL(upstream);
  if (target.protocol !== "http:" || !["localhost","127.0.0.1"].includes(target.hostname))
    throw Error("Use the local SSH forwarding address for the observer.");
  // the page gets this key in its url and has to send it with every write
  const key = randomUUID(), writer = new LaptopFiles(root);
  // these two scripts are served from the laptop, not from the Jetson
  const scripts = new Map([
    ["/recorder.js", await fs.readFile(path.join(__dirname, "../uav-observer/recorder.js"))],
    ["/_laptop/preview-jpeg.js", await fs.readFile(path.join(__dirname, "preview-jpeg.js"))],
  ]);
  let origin, tail = Promise.resolve(), outstanding = 0;

  const server = http.createServer(async (request, response) => {
    const rx = performance.now();
    const fail = (code, message) => {
      response.writeHead(code, {"Cache-Control":"no-store"});
      response.end(message);
    };
    // only pages that were loaded from this proxy may use it
    if (request.headers.host !== new URL(origin).host ||
        (request.headers.origin && request.headers.origin !== origin)) return fail(403, "Local dashboard only");
    const url = new URL(request.url, origin);
    if (url.origin !== origin) return fail(403, "Local dashboard only");

    if (request.method === "GET" && scripts.has(url.pathname)) {
      response.writeHead(200, {"Content-Type":"text/javascript; charset=utf-8", "Cache-Control":"no-store"});
      return response.end(scripts.get(url.pathname));
    }

    if (url.pathname === "/_laptop/write") {
      if (request.method !== "POST" || request.headers["x-recorder-key"] !== key) return fail(403, "Invalid recording key");
      if (outstanding >= 4) return fail(503, "Laptop writer is busy.");
      outstanding++;
      try {
        const chunks = [];
        let bytes = 0;
        for await (const chunk of request) {
          bytes += chunk.length;
          if (bytes > 21*1024*1024) throw Error("Laptop batch too large.");
          chunks.push(chunk);
        }
        // "tail" chains the batches, so they are written one after the other in the order they arrived
        const work = tail.then(() => writer.batch(Buffer.concat(chunks),
          Number(request.headers["x-writer-batch"]), Number(request.headers["x-page-sent-ms"]), rx));
        tail = work.catch(() => {});
        const result = await work;
        response.writeHead(200, {"Content-Type":"application/json", "Cache-Control":"no-store"});
        response.end(JSON.stringify(result));
      } catch (error) {
        fail(409, error.message);
      } finally {
        outstanding--;
      }
      return;
    }

    // everything else goes to the observer. The recording key is removed first, it stays on the laptop.
    url.searchParams.delete("record");
    const headers = {host:target.host};
    for (const name of ["content-length","content-type","accept"]) {
      if (request.headers[name]) headers[name] = request.headers[name];
    }
    const upstreamRequest = http.request({host:target.hostname, port:target.port || 80,
      path:url.pathname + url.search, method:request.method, headers}, source => {
      response.writeHead(source.statusCode, {...source.headers, "referrer-policy":"no-referrer"});
      source.on("error", () => response.destroy());
      source.pipe(response);
    });
    upstreamRequest.on("error", error => {
      if (response.headersSent) response.destroy();
      else fail(502, error.message);
    });
    response.on("close", () => upstreamRequest.destroy());
    request.pipe(upstreamRequest);
  });

  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, "127.0.0.1", resolve);
  });
  origin = "http://127.0.0.1:" + server.address().port;
  const close = async () => {
    server.closeAllConnections();
    server.close();
    await tail;
    await writer.close();
  };
  return {url:origin + "/?record=" + key, server, close};
}

if (require.main === module) {
  const root = process.argv[2] || path.resolve(__dirname, "../../video/experiment-runs");
  start(root).then(service => {
    console.log("Open this URL in one Edge or Chrome tab:\n" + service.url + "\nRecording root: " + path.resolve(root));
    process.once("SIGINT", async () => { await service.close(); });
  }).catch(error => {
    console.error(error.message);
    process.exitCode = 1;
  });
}
module.exports = {start};
