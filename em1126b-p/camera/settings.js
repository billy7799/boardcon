"use strict";

const controls = document.getElementById("controls");
const reset = document.getElementById("reset");
const status = document.getElementById("status");
const inputs = Object.fromEntries(
  ["brightness", "gamma", "saturation", "mic_gain"].map(key => [key, document.getElementById(key)])
);

let defaults;
let confirmed = {};
let pending = {};
let timer;
let sending = false;

function showStatus(message, error = false) {
  status.textContent = message;
  status.dataset.error = String(error);
}

function display(key, value) {
  inputs[key].value = value;
  document.getElementById(key + "-value").value = value + (key === "saturation" ? "%" : "");
}

async function fetchSettings(options) {
  const response = await fetch("/api/settings", options);
  if (!response.ok) throw new Error("Camera settings request failed");
  return response.json();
}

async function flush() {
  if (sending || Object.keys(pending).length === 0) return;
  sending = true;
  const batch = pending;
  pending = {};
  try {
    const { values } = await fetchSettings({
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Camera-Settings": "1" },
      body: JSON.stringify(batch)
    });
    confirmed = values;
    for (const [key, value] of Object.entries(confirmed)) {
      if (!(key in pending)) display(key, value);
    }
    if (!Object.keys(pending).length) showStatus("적용 및 저장 완료");
  } catch {
    for (const [key, value] of Object.entries(confirmed)) {
      if (!(key in pending)) display(key, value);
    }
    showStatus("적용을 확인할 수 없습니다. 연결을 확인해 주세요.", true);
  } finally {
    sending = false;
    if (Object.keys(pending).length) schedule();
  }
}

function schedule() {
  clearTimeout(timer);
  timer = setTimeout(flush, 140);
}

for (const [key, input] of Object.entries(inputs)) {
  input.addEventListener("input", () => {
    pending[key] = input.valueAsNumber;
    display(key, pending[key]);
    showStatus("적용 중");
    schedule();
  });
}

reset.addEventListener("click", () => {
  pending = { ...defaults };
  for (const [key, value] of Object.entries(defaults)) display(key, value);
  showStatus("기본값 적용 중");
  clearTimeout(timer);
  flush();
});

fetchSettings()
  .then(({ values, defaults: initial, limits }) => {
    confirmed = values;
    defaults = initial;
    for (const [key, input] of Object.entries(inputs)) {
      [input.min, input.max] = limits[key];
      display(key, values[key]);
    }
    controls.disabled = false;
    showStatus("카메라 설정 연결됨");
  })
  .catch(() => showStatus("설정을 불러올 수 없습니다. 페이지를 새로고침해 주세요.", true));


const streamStart = document.getElementById("stream-start");
const streamStop = document.getElementById("stream-stop");
const streamStatus = document.getElementById("stream-status");
const streamUrl = document.getElementById("stream-url");
let streamBusy = false;

async function updateStream(enabled) {
  if (streamBusy) return;
  streamBusy = true;
  const changing = typeof enabled === "boolean";
  if (changing) {
    streamStart.disabled = true;
    streamStop.disabled = true;
    streamStatus.textContent = enabled ? "시작 중" : "중지 중";
  }
  try {
    const options = changing ? {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Camera-Settings": "1" },
      body: JSON.stringify({ enabled })
    } : undefined;
    const response = await fetch("/api/stream", options);
    if (!response.ok) throw new Error("RTSP request failed");
    const state = await response.json();
    streamStatus.textContent = state.enabled ? "실행 중" : "중지됨";
    streamUrl.textContent = state.url;
    streamStart.disabled = state.enabled;
    streamStop.disabled = !state.enabled;
  } catch {
    streamStatus.textContent = changing ? "변경에 실패했습니다. 상태를 다시 확인합니다." : "상태를 확인할 수 없습니다.";
  } finally {
    streamBusy = false;
  }
}

streamStart.addEventListener("click", () => updateStream(true));
streamStop.addEventListener("click", () => updateStream(false));
updateStream();
setInterval(updateStream, 5000);


const aiOn = document.getElementById("ai-on");
const aiOff = document.getElementById("ai-off");
const aiStatus = document.getElementById("ai-status");
let aiBusy = false;

async function updateAI(enabled) {
  if (aiBusy) return;
  aiBusy = true;
  const changing = typeof enabled === "boolean";
  if (changing) {
    aiOn.disabled = true;
    aiOff.disabled = true;
    aiStatus.textContent = "적용 중";
  }
  try {
    const response = await fetch("/api/ai", changing ? {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Camera-Settings": "1" },
      body: JSON.stringify({ enabled })
    } : undefined);
    if (!response.ok) throw new Error("AI request failed");
    const state = await response.json();
    aiOn.disabled = state.enabled && !state.error;
    aiOff.disabled = !state.enabled;
    aiStatus.textContent = state.error ? "NPU 검출 오류" : state.enabled ? "켜짐 · RV1126B NPU" : "꺼짐";
  } catch {
    aiStatus.textContent = changing ? "변경을 확인할 수 없습니다." : "상태를 확인할 수 없습니다.";
  } finally {
    aiBusy = false;
  }
}

aiOn.addEventListener("click", () => updateAI(true));
aiOff.addEventListener("click", () => updateAI(false));
updateAI();
setInterval(updateAI, 5000);

const recordingInputs = Object.fromEntries(["video", "audio"].map(name => [name, {
  on: document.getElementById("recording-" + name + "-on"),
  off: document.getElementById("recording-" + name + "-off"),
  status: document.getElementById("recording-" + name + "-status"),
}]));
const recordingLabels = {
  off: "꺼짐",
  starting: "시작 대기 중",
  failed: "저장 서비스 오류",
  stream_off: "RTSP 시작 대기 중",
  storage_unavailable: "저장 장치를 확인해 주세요",
  storage_full: "저장 공간 부족",
};
const recordingMessage = document.getElementById("recording-message");
let recordingBusy = false;

async function updateRecording(name, enabled) {
  if (recordingBusy) return;
  recordingBusy = true;
  if (name) {
    for (const { on, off } of Object.values(recordingInputs)) {
      on.disabled = off.disabled = true;
    }
    recordingMessage.textContent = "저장 설정 적용 중";
  }
  try {
    const response = await fetch("/api/recording", name ? {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Camera-Settings": "1" },
      body: JSON.stringify({ [name]: enabled }),
    } : undefined);
    if (!response.ok) throw new Error("Recording request failed");
    const state = await response.json();
    for (const [key, fields] of Object.entries(recordingInputs)) {
      const channel = state[key];
      fields.on.disabled = channel.enabled;
      fields.off.disabled = !channel.enabled;
      fields.status.textContent = channel.status === "active"
        ? key === "video" ? "녹화 서비스 실행 중" : "음성 감지 중"
        : recordingLabels[channel.status] || "상태 확인 필요";
    }
    if (name) recordingMessage.textContent = recordingLabels[state.rejected] || "";
  } catch {
    recordingMessage.textContent = "저장 상태를 확인할 수 없습니다.";
  } finally {
    recordingBusy = false;
  }
}

for (const [name, { on, off }] of Object.entries(recordingInputs)) {
  on.addEventListener("click", () => updateRecording(name, true));
  off.addEventListener("click", () => updateRecording(name, false));
}
updateRecording();
setInterval(updateRecording, 4000);
