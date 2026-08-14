const CARD_VERSION = "0.8.27";
const MAX_TALK_HOLD_MS = 25000;
const SESSION_TIMEOUT_MS = 30000;
const WEBRTC_CONNECT_TIMEOUT_MS = 8000;
const WEBRTC_RETRY_DELAY_MS = 500;
const WEBRTC_MAX_ATTEMPTS = 2;
const HANGUP_SIGNALING_GRACE_MS = 150;

class LocalDoorbellCallCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = null;
    this._hass = null;
    this._callState = "idle";
    this._statusDetail = "";
    this._listenEnabled = false;
    this._microphoneActive = false;
    this._talkHeld = false;
    this._microphoneRequestId = 0;
    this._microphoneStream = null;
    this._talkTimer = null;
    this._sessionTimer = null;
    this._hangupPending = false;
    this._callRequestId = 0;
    this._videoElement = null;
    this._peerConnection = null;
    this._remoteStream = null;
    this._talkSender = null;
    this._webrtcUnsubscribe = null;
    this._webrtcSessionId = null;
    this._localCandidates = [];
    this._remoteCandidates = [];
    this._webrtcReadyResolve = null;
    this._webrtcReadyReject = null;
    this._webrtcReadyTimer = null;
    this._doorbellPreviewAttempted = false;
    this._doorbellPreviewCheckScheduled = false;
    this._doorbellPreviewLastCheckedUrl = null;
    this._doorbellPreviewTimers = [];
    this._previewPosterUrl = null;
    this._doorbellAlertStopTimers = [];
  }

  setConfig(config) {
    if (!config.camera_entity) {
      throw new Error("camera_entity is required");
    }
    this._config = {
      title: "Doorbell",
      stream_entity: "sensor.local_doorbell_stream_viewer",
      gate_entity: "cover.gate_1",
      notification_service: null,
      notification_tag: "doorbell",
      ...config,
    };
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._updateControls();
    this._scheduleDoorbellPreviewCheck();
  }

  connectedCallback() {
    this._scheduleDoorbellPreviewCheck();
  }

  _scheduleDoorbellPreviewCheck() {
    // Deep-linked from the motion/ring notification (?doorbell_preview=<url-
    // encoded snapshot path>) -- show the exact photo that was just captured
    // in the video area instead of leaving the card blank, so the user can
    // see who/what triggered it before deciding whether to answer. This
    // deliberately does NOT auto-connect live audio/video: doing that
    // without any explicit action felt presumptuous (owner's call, 2026-08-
    // 06) -- Answer stays a real decision, just an informed one now.
    //
    // Checked repeatedly over a few seconds rather than once: whether the
    // URL already reflects the marker by the time this element is created/
    // gets its first hass can race the app's own navigation, depending on
    // cold start vs. already-running and how the dashboard router settles
    // the final URL.
    //
    // Timer handles are tracked and cleared on disconnect -- HA's dashboard
    // rendering can destroy and recreate this element during load, and an
    // untracked setTimeout from an old, detached instance is how the
    // previous auto-*answer* version of this caused overlapping connection
    // attempts (repeated go2rtc "EOF"/"start from CONN state" errors against
    // the device's single RTSP client slot) -- purely cosmetic now that this
    // only sets a poster attribute, but keep the same discipline regardless.
    let currentUrl = null;
    try {
      currentUrl = window.location.href;
    } catch (_error) {
      currentUrl = null;
    }
    if (
      this._doorbellPreviewAttempted ||
      this._doorbellPreviewCheckScheduled ||
      currentUrl === this._doorbellPreviewLastCheckedUrl
    ) {
      return;
    }
    this._doorbellPreviewCheckScheduled = true;
    const delays = [0, 300, 800, 1500, 3000];
    this._doorbellPreviewTimers = delays.map((delay, index) =>
      setTimeout(() => {
        this._maybeShowDoorbellPreview();
        if (index === delays.length - 1 && !this._doorbellPreviewAttempted) {
          this._doorbellPreviewCheckScheduled = false;
          this._doorbellPreviewTimers = [];
          try {
            this._doorbellPreviewLastCheckedUrl = window.location.href;
          } catch (_error) {
            this._doorbellPreviewLastCheckedUrl = currentUrl;
          }
        }
      }, delay)
    );
  }

  _clearDoorbellPreviewTimers() {
    (this._doorbellPreviewTimers || []).forEach((timer) => clearTimeout(timer));
    this._doorbellPreviewTimers = [];
    this._doorbellPreviewCheckScheduled = false;
  }

  _maybeShowDoorbellPreview() {
    if (this._doorbellPreviewAttempted || !this.isConnected || !this._hass) {
      return;
    }
    let previewUrl = null;
    try {
      previewUrl = new URLSearchParams(window.location.search).get(
        "doorbell_preview"
      );
    } catch (error) {
      previewUrl = null;
    }
    if (!previewUrl) {
      return;
    }
    this._doorbellPreviewAttempted = true;
    this._clearDoorbellPreviewTimers();
    // Setting a poster is purely cosmetic (HTML5 only shows it while no
    // video is actually loaded/playing) so it's harmless regardless of
    // _callState -- gating it on "idle" here was the bug: if state wasn't
    // idle on the exact retry tick that found the URL param, the attempted
    // flag still got set, permanently skipping every later retry too.
    this._previewPosterUrl = previewUrl;
    if (this._videoElement) {
      this._videoElement.poster = previewUrl;
    }
    // The poster alone was still invisible: .media-placeholder is a
    // separate, absolutely-positioned overlay that fully covers the video
    // element until .media gets the "streaming" class, which _updateControls
    // only ever applied for a genuine live WebRTC video track -- never for
    // a poster-only preview. Refresh controls now so the placeholder hides
    // and the poster actually becomes visible.
    //
    // Deliberately does NOT stop the phone alerting here -- merely seeing
    // this screen isn't a decision. It should keep ringing (owner's call,
    // 2026-08-06) until Answer or Hang up is actually pressed; see
    // _stopDoorbellAlert, called from both.
    this._updateControls();
  }

  _stopDoorbellAlert() {
    // Fired once, immediately, plus a few retries over the next several
    // seconds -- not just once. The critical/alarm-channel push can still
    // be in flight (FCM/APNS delivery isn't instant) when the first clear
    // lands, in which case there's nothing on the phone yet to dismiss; the
    // real notification then shows up moments later and just plays through
    // since nothing clears it again. Same retry-window pattern already used
    // for the preview check above. Old timers are cleared first so a rapid
    // Answer-then-Hangup (or vice versa) doesn't pile up overlapping runs.
    this._clearDoorbellAlertStopTimers();
    this._doorbellAlertStopTimers = [0, 2000, 5000].map((delay) =>
      setTimeout(() => this._sendClearDoorbellNotification(), delay)
    );
  }

  _sendClearDoorbellNotification() {
    if (!this._hass) {
      return;
    }
    const configuredService = this._config?.notification_service;
    const mobileServices = Object.keys(this._hass.services?.notify || {}).filter(
      (service) => service.startsWith("mobile_app_"),
    );
    // When the panel has no explicit phone configured, fan the tag-scoped
    // clear out to every Companion App target. A clear_notification command
    // can only remove the matching `doorbell` tag, so this is safe on homes
    // with old phones or multiple household phones and avoids silently doing
    // nothing merely because more than one mobile_app service exists.
    const services = configuredService ? [configuredService] : mobileServices;
    if (!services.length) {
      return;
    }
    services.forEach((service) => {
      const serviceName = service.startsWith("notify.")
        ? service.slice("notify.".length)
        : service;
      if (!serviceName) {
        return;
      }
      this._hass
        .callService("notify", serviceName, {
          message: "clear_notification",
          data: { tag: this._config.notification_tag },
        })
        .catch(() => {});
    });
  }

  _clearDoorbellAlertStopTimers() {
    (this._doorbellAlertStopTimers || []).forEach((timer) => clearTimeout(timer));
    this._doorbellAlertStopTimers = [];
  }

  getCardSize() {
    return 7;
  }

  disconnectedCallback() {
    this._clearDoorbellPreviewTimers();
    this._clearDoorbellAlertStopTimers();
    this._callRequestId += 1;
    this._clearSessionTimer();
    const wasActive = this._isCallActive() || this._callState === "connecting";
    Promise.resolve(this._stopWebRtc())
      .catch(() => {})
      .then(() => {
        if (wasActive && this._hass) {
          return this._hass.callService("local_doorbell", "stop_talk");
        }
        return undefined;
      })
      .catch(() => {});
  }

  _render() {
    if (!this.shadowRoot) {
      return;
    }
    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          letter-spacing: 0;
        }
        ha-card {
          overflow: hidden;
          border-radius: var(--ha-card-border-radius, 8px);
        }
        .header {
          min-height: 48px;
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 12px;
          padding: 0 16px;
          border-bottom: 1px solid var(--divider-color);
        }
        .title {
          min-width: 0;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
          font-size: 16px;
          font-weight: 500;
          color: var(--primary-text-color);
        }
        .status {
          flex: 0 0 auto;
          display: inline-flex;
          align-items: center;
          gap: 7px;
          font-size: 12px;
          color: var(--secondary-text-color);
        }
        .status-dot {
          width: 8px;
          height: 8px;
          border-radius: 50%;
          background: var(--disabled-text-color);
        }
        .status-dot.connected {
          background: var(--success-color, #2e7d32);
        }
        .status-dot.talking {
          background: var(--warning-color, #ed6c02);
        }
        .status-dot.error {
          background: var(--error-color, #d32f2f);
        }
        .media {
          position: relative;
          width: 100%;
          aspect-ratio: 16 / 9;
          overflow: hidden;
          background: #101214;
        }
        .doorbell-video {
          display: block;
          width: 100%;
          height: 100%;
          object-fit: contain;
          background: #101214;
        }
        .media-placeholder {
          position: absolute;
          inset: 0;
          display: grid;
          place-items: center;
          color: #9aa0a6;
          background: #101214;
        }
        .media-placeholder ha-icon {
          --mdc-icon-size: 42px;
        }
        .media.streaming .media-placeholder {
          display: none;
        }
        .controls {
          position: relative;
          z-index: 1;
          min-height: 76px;
          display: flex;
          align-items: center;
          justify-content: center;
          gap: 24px;
          padding: 10px 16px;
        }
        button {
          width: 52px;
          height: 52px;
          flex: 0 0 52px;
          display: inline-grid;
          place-items: center;
          padding: 0;
          border: 0;
          border-radius: 50%;
          cursor: pointer;
          color: #fff;
          background: var(--primary-color);
          touch-action: none;
          transition: filter 120ms ease, transform 120ms ease;
        }
        button:hover:not(:disabled) {
          filter: brightness(1.08);
        }
        button:active:not(:disabled),
        button.active {
          transform: scale(0.94);
        }
        button:focus-visible {
          outline: 3px solid var(--primary-color);
          outline-offset: 3px;
        }
        button:disabled {
          cursor: default;
          color: var(--primary-text-color);
          background: var(--divider-color);
          opacity: 0.55;
        }
        .answer {
          background: var(--success-color, #2e7d32);
        }
        .hangup {
          background: var(--error-color, #d32f2f);
        }
        .talk.active {
          background: var(--warning-color, #ed6c02);
        }
        .gate {
          background: var(--info-color, #0288d1);
        }
        .gate[hidden] {
          display: none;
        }
        ha-icon {
          --mdc-icon-size: 25px;
        }
        .detail {
          min-height: 20px;
          padding: 0 16px 10px;
          overflow-wrap: anywhere;
          text-align: center;
          font-size: 12px;
          color: var(--secondary-text-color);
        }
        .detail:empty {
          display: none;
        }
        .gate-status {
          padding: 0 16px 10px;
          text-align: center;
          font-size: 12px;
          color: var(--secondary-text-color);
        }
        .gate-status:empty {
          display: none;
        }
      </style>
      <ha-card>
        <div class="header">
          <div class="title"></div>
          <div class="status">
            <span class="status-dot"></span>
            <span class="status-label">Idle</span>
          </div>
        </div>
        <div class="media">
          <video class="doorbell-video" autoplay playsinline muted></video>
          <div class="media-placeholder" aria-label="Camera idle">
            <ha-icon icon="mdi:video-off-outline"></ha-icon>
          </div>
        </div>
        <div class="controls">
          <button class="answer" type="button" title="Answer" aria-label="Answer">
            <ha-icon icon="mdi:phone"></ha-icon>
          </button>
          <button class="listen" type="button" title="Doorbell audio" aria-label="Doorbell audio" disabled>
            <ha-icon icon="mdi:volume-off"></ha-icon>
          </button>
          <button class="talk" type="button" title="Hold to talk" aria-label="Hold to talk" disabled>
            <ha-icon icon="mdi:microphone"></ha-icon>
          </button>
          <button class="hangup" type="button" title="Hang up" aria-label="Hang up" disabled>
            <ha-icon icon="mdi:phone-hangup"></ha-icon>
          </button>
          <button class="gate" type="button" title="Open gate" aria-label="Open gate" hidden>
            <ha-icon icon="mdi:gate-open"></ha-icon>
          </button>
        </div>
        <div class="gate-status"></div>
        <div class="detail"></div>
      </ha-card>
    `;

    this._videoElement = this.shadowRoot.querySelector(".doorbell-video");
    this.shadowRoot.querySelector(".answer").addEventListener("click", () => {
      this._answer();
    });
    this.shadowRoot.querySelector(".hangup").addEventListener("click", () => {
      this._hangup();
    });
    this.shadowRoot.querySelector(".listen").addEventListener("click", () => {
      this._toggleListen();
    });
    this.shadowRoot.querySelector(".gate").addEventListener("click", () => {
      this._openGate();
    });
    const talk = this.shadowRoot.querySelector(".talk");
    talk.addEventListener("pointerdown", (event) => this._beginTalk(event));
    for (const eventName of ["pointerup", "pointercancel", "lostpointercapture"]) {
      talk.addEventListener(eventName, () => this._endTalk());
    }
    this._applyMediaAudio();
    this._updateControls();
  }

  _startSessionTimer() {
    this._clearSessionTimer();
    this._sessionTimer = window.setTimeout(
      () => this._hangup(),
      SESSION_TIMEOUT_MS,
    );
  }

  _clearSessionTimer() {
    if (this._sessionTimer) {
      window.clearTimeout(this._sessionTimer);
      this._sessionTimer = null;
    }
  }

  _isCallActive() {
    return this._callState === "connected" || this._callState === "talking";
  }

  _streamRunning() {
    const entityId = this._config?.stream_entity;
    return Boolean(entityId && this._hass?.states?.[entityId]?.state === "running");
  }

  _updateControls() {
    if (!this.shadowRoot || !this._config) {
      return;
    }
    const active = this._isCallActive();
    const hasVideo = Boolean(
      this._remoteStream?.getVideoTracks().some((track) => track.readyState === "live"),
    );
    this.shadowRoot
      .querySelector(".media")
      .classList.toggle("streaming", hasVideo || Boolean(this._previewPosterUrl));
    const secureMicrophone = Boolean(
      window.isSecureContext && navigator.mediaDevices?.getUserMedia,
    );
    this.shadowRoot.querySelector(".title").textContent = this._config.title;
    this.shadowRoot.querySelector(".answer").disabled =
      active || this._callState === "connecting" || this._callState === "ending";
    const listen = this.shadowRoot.querySelector(".listen");
    listen.disabled = !active;
    listen.classList.toggle("active", this._listenEnabled);
    listen.querySelector("ha-icon").setAttribute(
      "icon",
      this._listenEnabled ? "mdi:volume-high" : "mdi:volume-off",
    );
    const talk = this.shadowRoot.querySelector(".talk");
    talk.disabled = !active || !secureMicrophone || !this._talkSender;
    talk.classList.toggle("active", this._microphoneActive);
    this.shadowRoot.querySelector(".hangup").disabled =
      !active &&
      this._callState !== "connecting" &&
      !this._streamRunning() &&
      !this._previewPosterUrl;

    const gate = this.shadowRoot.querySelector(".gate");
    const gateState = this._hass?.states[this._config.gate_entity]?.state;
    // Only shown when there's actually something to do -- hidden entirely
    // if the gate entity isn't available on this dashboard, already open,
    // or mid-transition (avoids a double-tap racing the gate's own travel
    // time; it reappears once state settles back to "closed").
    gate.hidden = gateState !== "closed";

    const gateLabels = {
      open: "Gate 1 Open",
      closed: "Gate 1 Closed",
      opening: "Gate 1 Opening...",
      closing: "Gate 1 Closing...",
    };
    // Empty (not just hidden) when the entity is missing/unavailable/
    // unknown -- :empty CSS rule collapses it so a dashboard without the
    // gate entity configured doesn't show a dangling blank line.
    this.shadowRoot.querySelector(".gate-status").textContent =
      gateLabels[gateState] || "";

    const labels = {
      idle: "Idle",
      connecting: "Connecting",
      connected: "Connected",
      talking: "Talking",
      ending: "Ending",
      error: "Error",
    };
    this.shadowRoot.querySelector(".status-label").textContent =
      labels[this._callState] || "Idle";
    const dot = this.shadowRoot.querySelector(".status-dot");
    dot.className = `status-dot ${this._callState}`;
    const detail =
      !secureMicrophone && active
        ? "Secure connection required for microphone"
        : this._statusDetail;
    this.shadowRoot.querySelector(".detail").textContent = detail;
  }

  _setState(state, detail = "") {
    this._callState = state;
    this._statusDetail = detail;
    this._updateControls();
  }

  _toggleListen() {
    if (!this._isCallActive()) {
      return;
    }
    this._listenEnabled = !this._listenEnabled;
    this._applyMediaAudio();
    this._updateControls();
  }

  _openGate() {
    if (!this._hass) {
      return;
    }
    this._hass
      .callService("cover", "open_cover", {
        entity_id: this._config.gate_entity,
      })
      .catch(() => {});
  }

  _applyMediaAudio() {
    if (!this._videoElement) {
      return;
    }
    this._videoElement.defaultMuted = !this._listenEnabled;
    this._videoElement.muted = !this._listenEnabled;
    this._videoElement.volume = this._listenEnabled ? 1 : 0;
    this._videoElement.play().catch(() => {});
  }

  async _answer() {
    if (
      !this._hass ||
      this._hangupPending ||
      this._callState === "connecting" ||
      this._isCallActive()
    ) {
      return;
    }
    this._stopDoorbellAlert();
    this._clearSessionTimer();
    await this._stopWebRtc();
    this._listenEnabled = false;
    this._applyMediaAudio();
    this._setState("connecting");
    const requestId = ++this._callRequestId;
    try {
      await this._hass.callService("local_doorbell", "start_talk", {
        timeout_seconds: 30,
      });
      if (requestId !== this._callRequestId) {
        return;
      }
      await this._startWebRtcWithRetry(requestId);
      if (requestId !== this._callRequestId) {
        return;
      }
      this._setState("connected");
      this._startSessionTimer();
    } catch (error) {
      if (requestId !== this._callRequestId) {
        return;
      }
      await this._stopWebRtc();
      await this._hass.callService("local_doorbell", "stop_talk").catch(() => {});
      this._setState("error", this._errorMessage(error));
    }
  }

  async _hangup() {
    if (!this._hass || this._hangupPending) {
      return;
    }
    this._hangupPending = true;
    this._stopDoorbellAlert();
    this._callRequestId += 1;
    this._clearSessionTimer();
    this._listenEnabled = false;
    this._setState("ending");
    try {
      let failure = null;
      await this._stopWebRtc().catch((error) => {
        failure = error;
      });
      await this._delay(HANGUP_SIGNALING_GRACE_MS);
      await this._hass
        .callService("local_doorbell", "stop_talk")
        .catch((error) => {
          failure ||= error;
        });
      if (failure) throw failure;
      this._setState("idle");
    } catch (error) {
      this._setState("error", this._errorMessage(error));
    } finally {
      this._hangupPending = false;
    }
  }

  async _startWebRtcWithRetry(requestId) {
    let lastError = new Error("WebRTC connection failed");
    for (let attempt = 1; attempt <= WEBRTC_MAX_ATTEMPTS; attempt += 1) {
      try {
        await this._startWebRtc();
        return;
      } catch (error) {
        lastError = error;
        await this._stopWebRtc();
        if (requestId !== this._callRequestId) {
          throw error;
        }
        if (attempt < WEBRTC_MAX_ATTEMPTS) {
          await this._delay(WEBRTC_RETRY_DELAY_MS);
        }
      }
    }
    throw lastError;
  }

  _delay(milliseconds) {
    return new Promise((resolve) => window.setTimeout(resolve, milliseconds));
  }

  async _startWebRtc() {
    if (!this._hass || !this._config || !this._videoElement) {
      throw new Error("Home Assistant camera is not ready");
    }
    if (!window.RTCPeerConnection) {
      throw new Error("WebRTC is not supported in this browser");
    }

    const clientConfig = await this._hass.callWS({
      type: "camera/webrtc/get_client_config",
      entity_id: this._config.camera_entity,
    });
    const peerConnection = new RTCPeerConnection(
      clientConfig?.configuration || {},
    );
    this._peerConnection = peerConnection;
    this._remoteStream = new MediaStream();
    this._webrtcSessionId = null;
    this._localCandidates = [];
    this._remoteCandidates = [];

    if (clientConfig?.dataChannel) {
      peerConnection.createDataChannel(clientConfig.dataChannel);
    }

    peerConnection.addEventListener("icecandidate", (event) => {
      this._handleLocalCandidate(event.candidate);
    });
    peerConnection.addEventListener("connectionstatechange", () => {
      if (
        this._peerConnection === peerConnection &&
        ["failed", "disconnected"].includes(peerConnection.connectionState)
      ) {
        this._failWebRtc(new Error(`WebRTC ${peerConnection.connectionState}`));
      }
    });
    peerConnection.addEventListener("track", (event) => {
      if (this._peerConnection !== peerConnection || !this._remoteStream) {
        return;
      }
      if (!this._remoteStream.getTracks().includes(event.track)) {
        this._remoteStream.addTrack(event.track);
      }
      this._videoElement.srcObject = this._remoteStream;
      this._applyMediaAudio();
      this._updateControls();
    });

    this._talkSender = peerConnection.addTransceiver("audio", {
      direction: "sendonly",
    }).sender;
    peerConnection.addTransceiver("audio", { direction: "recvonly" });
    peerConnection.addTransceiver("video", { direction: "recvonly" });

    const ready = new Promise((resolve, reject) => {
      this._webrtcReadyResolve = resolve;
      this._webrtcReadyReject = reject;
      this._webrtcReadyTimer = window.setTimeout(
        () => reject(new Error("Timed out waiting for the WebRTC video stream")),
        WEBRTC_CONNECT_TIMEOUT_MS,
      );
    });
    this._videoElement.addEventListener(
      "loadeddata",
      () => this._resolveWebRtcReady(),
      { once: true },
    );

    const offer = await peerConnection.createOffer({
      offerToReceiveAudio: true,
      offerToReceiveVideo: true,
    });
    await peerConnection.setLocalDescription(offer);
    if (this._peerConnection !== peerConnection) {
      throw new Error("WebRTC session was closed");
    }

    this._webrtcUnsubscribe = this._hass.connection.subscribeMessage(
      (event) => {
        this._handleWebRtcEvent(event).catch((error) => {
          this._failWebRtc(error);
        });
      },
      {
        type: "camera/webrtc/offer",
        entity_id: this._config.camera_entity,
        offer: offer.sdp,
      },
    );
    this._webrtcUnsubscribe.catch((error) => this._failWebRtc(error));
    await ready;
  }

  async _handleWebRtcEvent(event) {
    if (!this._peerConnection) {
      return;
    }
    if (event.type === "session") {
      this._webrtcSessionId = event.session_id;
      const candidates = this._localCandidates.splice(0);
      await Promise.all(candidates.map((candidate) => this._sendCandidate(candidate)));
      return;
    }
    if (event.type === "answer") {
      await this._peerConnection.setRemoteDescription({
        type: "answer",
        sdp: event.answer,
      });
      const candidates = this._remoteCandidates.splice(0);
      await Promise.all(
        candidates.map((candidate) => this._peerConnection?.addIceCandidate(candidate)),
      );
      return;
    }
    if (event.type === "candidate" && event.candidate?.candidate) {
      const candidate = new RTCIceCandidate(
        event.candidate.sdpMid || event.candidate.sdpMLineIndex != null
          ? event.candidate
          : { ...event.candidate, sdpMid: "0" },
      );
      if (this._peerConnection.remoteDescription) {
        await this._peerConnection.addIceCandidate(candidate);
      } else {
        this._remoteCandidates.push(candidate);
      }
      return;
    }
    if (event.type === "error") {
      throw new Error(event.message || "Home Assistant WebRTC signaling failed");
    }
  }

  _handleLocalCandidate(candidate) {
    if (!candidate?.candidate || !this._peerConnection) {
      return;
    }
    const value = candidate.toJSON();
    if (this._webrtcSessionId) {
      this._sendCandidate(value).catch((error) => this._failWebRtc(error));
    } else {
      this._localCandidates.push(value);
    }
  }

  _sendCandidate(candidate) {
    return this._hass.callWS({
      type: "camera/webrtc/candidate",
      entity_id: this._config.camera_entity,
      session_id: this._webrtcSessionId,
      candidate,
    });
  }

  _resolveWebRtcReady() {
    if (!this._webrtcReadyResolve) {
      return;
    }
    const resolve = this._webrtcReadyResolve;
    this._clearWebRtcReady();
    resolve();
    this._updateControls();
  }

  _failWebRtc(error) {
    if (this._webrtcReadyReject) {
      const reject = this._webrtcReadyReject;
      this._clearWebRtcReady();
      reject(error);
      return;
    }
    if (this._isCallActive()) {
      this._setState("error", this._errorMessage(error));
      this._stopWebRtc();
    }
  }

  _clearWebRtcReady() {
    if (this._webrtcReadyTimer) {
      window.clearTimeout(this._webrtcReadyTimer);
      this._webrtcReadyTimer = null;
    }
    this._webrtcReadyResolve = null;
    this._webrtcReadyReject = null;
  }

  async _stopWebRtc() {
    if (this._webrtcReadyReject) {
      const reject = this._webrtcReadyReject;
      this._clearWebRtcReady();
      reject(new Error("WebRTC session was closed"));
    } else {
      this._clearWebRtcReady();
    }
    await this._stopMicrophone();

    const peerConnection = this._peerConnection;
    this._peerConnection = null;
    this._talkSender = null;
    if (peerConnection) {
      peerConnection.close();
    }

    for (const track of this._remoteStream?.getTracks() || []) {
      track.stop();
    }
    this._remoteStream = null;
    if (this._videoElement) {
      this._videoElement.pause();
      this._videoElement.srcObject = null;
      this._videoElement.removeAttribute("src");
      this._videoElement.load();
    }

    const unsubscribe = this._webrtcUnsubscribe;
    this._webrtcUnsubscribe = null;
    if (unsubscribe) {
      try {
        const removeSubscription = await Promise.resolve(unsubscribe);
        await removeSubscription();
      } catch (_error) {
        // The local media objects are closed; signaling cleanup is best-effort.
      }
    }
    this._webrtcSessionId = null;
    this._localCandidates = [];
    this._remoteCandidates = [];
    this._updateControls();
  }

  async _beginTalk(event) {
    if (!this._isCallActive() || this._microphoneActive || this._talkHeld) {
      return;
    }
    event.preventDefault();
    this._talkHeld = true;
    event.currentTarget.setPointerCapture?.(event.pointerId);
    try {
      if (await this._startMicrophone()) {
        this._setState("talking");
      }
    } catch (error) {
      await this._stopMicrophone();
      if (this._callState !== "error") {
        this._setState("connected", this._errorMessage(error));
      }
    }
  }

  async _endTalk() {
    this._talkHeld = false;
    if (!this._microphoneActive && !this._microphoneStream) {
      this._microphoneRequestId += 1;
      return;
    }
    await this._stopMicrophone();
    if (this._callState !== "error") {
      this._setState("connected");
    }
  }

  async _startMicrophone() {
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
      throw new Error("Open Home Assistant over HTTPS to use the microphone");
    }
    if (!this._talkSender || !this._peerConnection) {
      throw new Error("WebRTC talkback is not connected");
    }

    const requestId = ++this._microphoneRequestId;
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    });
    const track = stream.getAudioTracks()[0];
    if (
      !track ||
      requestId !== this._microphoneRequestId ||
      !this._talkHeld ||
      !this._talkSender ||
      !this._peerConnection
    ) {
      stream.getTracks().forEach((item) => item.stop());
      return false;
    }

    this._microphoneStream = stream;
    track.enabled = true;
    try {
      await this._talkSender.replaceTrack(track);
    } catch (error) {
      stream.getTracks().forEach((item) => item.stop());
      this._microphoneStream = null;
      throw error;
    }
    if (requestId !== this._microphoneRequestId || !this._talkHeld) {
      await this._stopMicrophone();
      return false;
    }

    this._microphoneActive = true;
    this._talkTimer = window.setTimeout(() => this._endTalk(), MAX_TALK_HOLD_MS);
    this._updateControls();
    return true;
  }

  async _stopMicrophone() {
    this._microphoneRequestId += 1;
    this._talkHeld = false;
    if (this._talkTimer) {
      window.clearTimeout(this._talkTimer);
      this._talkTimer = null;
    }
    const stream = this._microphoneStream;
    this._microphoneStream = null;
    if (this._talkSender?.track) {
      await this._talkSender.replaceTrack(null).catch(() => {});
    }
    for (const track of stream?.getTracks() || []) {
      track.stop();
    }
    this._microphoneActive = false;
    this._updateControls();
  }

  _errorMessage(error) {
    return error?.message || String(error);
  }
}

if (!customElements.get("local-doorbell-call-card")) {
  customElements.define("local-doorbell-call-card", LocalDoorbellCallCard);
}

window.customCards = window.customCards || [];
if (!window.customCards.some((card) => card.type === "local-doorbell-call-card")) {
  window.customCards.push({
    type: "local-doorbell-call-card",
    name: "Local Doorbell Call",
    description: "Native doorbell video, audio, and hold-to-talk controls.",
    preview: false,
    documentationURL: "/local_doorbell/local-doorbell-call-card.js",
  });
}

console.info(`Local Doorbell Call Card ${CARD_VERSION}`);

class LocalDoorbellCallPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._card = null;
    this._configured = false;
  }

  connectedCallback() {
    this._render();
    this._configureCard();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
    this._configureCard();
    if (this._configured) {
      this._card.hass = hass;
    }
  }

  set narrow(value) {
    this.toggleAttribute("narrow", Boolean(value));
  }

  set route(value) {
    this._route = value;
  }

  set panel(value) {
    this._panel = value;
  }

  _findEntity(defaultId, domain, requiredFragments) {
    const states = this._hass?.states || {};
    if (states[defaultId]) {
      return defaultId;
    }
    return (
      Object.keys(states).find(
        (entityId) =>
          entityId.startsWith(`${domain}.`) &&
          requiredFragments.every((fragment) => entityId.includes(fragment)),
      ) || defaultId
    );
  }

  _configureCard() {
    if (!this._card || !this._hass || this._configured) {
      return;
    }
    this._card.setConfig({
      title: "Front Door",
      camera_entity: this._findEntity(
        "camera.local_doorbell_camera",
        "camera",
        ["local_doorbell"],
      ),
      stream_entity: this._findEntity(
        "sensor.local_doorbell_stream_viewer",
        "sensor",
        ["local_doorbell", "stream"],
      ),
      gate_entity: this._findEntity("cover.gate_1", "cover", ["gate"]),
    });
    this._configured = true;
    this._card.hass = this._hass;
  }

  _render() {
    if (this._card) {
      return;
    }
    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          min-height: 100%;
          box-sizing: border-box;
          background: var(--primary-background-color);
        }
        main {
          box-sizing: border-box;
          width: min(100%, 760px);
          margin: 0 auto;
          padding: 24px 16px;
        }
        :host([narrow]) main { padding: 12px 8px; }
      </style>
      <main><local-doorbell-call-card></local-doorbell-call-card></main>`;
    this._card = this.shadowRoot.querySelector("local-doorbell-call-card");
  }
}

if (!customElements.get("ha-panel-local-doorbell-call-card")) {
  customElements.define(
    "ha-panel-local-doorbell-call-card",
    LocalDoorbellCallPanel,
  );
}

class LocalDoorbellPairingCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = { title: "Pair Doorbell", ttl_seconds: 900 };
    this._hass = null;
    this._expiresAt = null;
    this._countdownTimer = null;
  }

  setConfig(config) {
    this._config = {
      title: "Pair Doorbell",
      ttl_seconds: 900,
      ...config,
    };
    this._render();
    this._title.textContent = this._config.title;
  }

  set hass(hass) {
    this._render();
    this._hass = hass;
    const allowed = Boolean(hass.user?.is_admin);
    this.classList.toggle("admin-visible", allowed);
    this._ssid.disabled = !allowed;
    this._password.disabled = !allowed;
    this._generate.disabled = !allowed;
  }

  disconnectedCallback() {
    this._stopCountdown();
    this._hideQr();
  }

  getCardSize() {
    return 5;
  }

  _render() {
    if (this._title) {
      return;
    }
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: none; letter-spacing: 0; }
        :host(.admin-visible) { display: block; }
        ha-card { overflow: hidden; border-radius: var(--ha-card-border-radius, 8px); }
        .header {
          min-height: 48px; display: flex; align-items: center; padding: 0 16px;
          border-bottom: 1px solid var(--divider-color);
          font-size: 20px; font-weight: 500;
        }
        .body { display: grid; gap: 16px; padding: 16px; }
        .fields { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
        label { display: grid; gap: 6px; color: var(--secondary-text-color); font-size: 13px; }
        input[type="text"], input[type="password"] {
          box-sizing: border-box; width: 100%; min-height: 42px; padding: 8px 10px;
          border: 1px solid var(--divider-color); border-radius: 4px;
          background: var(--card-background-color); color: var(--primary-text-color);
          font: inherit;
        }
        .show-password { display: flex; align-items: center; gap: 8px; }
        .actions { display: flex; gap: 8px; justify-content: flex-end; }
        button {
          min-height: 40px; padding: 0 16px; border: 0; border-radius: 4px;
          background: var(--primary-color); color: var(--text-primary-color, white);
          font: inherit; font-weight: 500; cursor: pointer;
        }
        button.secondary {
          background: transparent; color: var(--primary-color);
          border: 1px solid var(--primary-color);
        }
        button:disabled { cursor: default; opacity: 0.45; }
        .qr { display: none; justify-items: center; gap: 10px; }
        .qr.visible { display: grid; }
        .qr img {
          width: min(100%, 360px); aspect-ratio: 1; object-fit: contain;
          background: white; image-rendering: pixelated;
        }
        .origin { color: var(--secondary-text-color); font-size: 12px; overflow-wrap: anywhere; }
        .status { min-height: 20px; color: var(--secondary-text-color); }
        .status.error { color: var(--error-color); }
        @media (max-width: 540px) { .fields { grid-template-columns: 1fr; } }
      </style>
      <ha-card>
        <div class="header"></div>
        <div class="body">
          <div class="fields">
            <label>Wi-Fi network<input id="ssid" type="text" autocomplete="off" maxlength="32"></label>
            <label>Wi-Fi password<input id="password" type="password" autocomplete="new-password" maxlength="63"></label>
          </div>
          <label class="show-password"><input id="show-password" type="checkbox">Show password</label>
          <div class="qr">
            <img alt="Doorbell registration QR code">
            <div class="origin"></div>
          </div>
          <div class="status" role="status" aria-live="polite"></div>
          <div class="actions">
            <button class="secondary" id="cancel" type="button" hidden>Cancel</button>
            <button id="generate" type="button">Generate QR</button>
          </div>
        </div>
      </ha-card>`;
    this._title = this.shadowRoot.querySelector(".header");
    this._ssid = this.shadowRoot.querySelector("#ssid");
    this._password = this.shadowRoot.querySelector("#password");
    this._generate = this.shadowRoot.querySelector("#generate");
    this._cancel = this.shadowRoot.querySelector("#cancel");
    this._qr = this.shadowRoot.querySelector(".qr");
    this._image = this.shadowRoot.querySelector(".qr img");
    this._origin = this.shadowRoot.querySelector(".origin");
    this._status = this.shadowRoot.querySelector(".status");
    this._title.textContent = this._config.title;
    this.shadowRoot.querySelector("#show-password").addEventListener("change", (event) => {
      this._password.type = event.target.checked ? "text" : "password";
    });
    this._generate.addEventListener("click", () => this._generateQr());
    this._cancel.addEventListener("click", () => this._cancelPairing());
  }

  async _generateQr() {
    if (!this._hass?.user?.is_admin) {
      this._setStatus("Administrator access required.", true);
      return;
    }
    this._generate.disabled = true;
    this._setStatus("Generating secure QR...", false);
    try {
      const response = await this._hass.callWS({
        type: "local_doorbell/pairing_qr",
        ssid: this._ssid.value,
        password: this._password.value,
        ttl_seconds: Math.max(30, Math.min(900, Number(this._config.ttl_seconds) || 900)),
      });
      this._password.value = "";
      this._image.src = response.image;
      this._origin.textContent = response.registration_origin;
      this._qr.classList.add("visible");
      this._cancel.hidden = false;
      this._expiresAt = Date.now() + response.expires_in * 1000;
      this._startCountdown();
    } catch (error) {
      this._setStatus(error?.message || String(error), true);
    } finally {
      this._generate.disabled = !this._hass?.user?.is_admin;
    }
  }

  async _cancelPairing() {
    this._cancel.disabled = true;
    try {
      await this._hass.callService("local_doorbell", "disarm_pairing");
      this._hideQr();
      this._setStatus("Pairing cancelled.", false);
    } catch (error) {
      this._setStatus(error?.message || String(error), true);
    } finally {
      this._cancel.disabled = false;
    }
  }

  _startCountdown() {
    this._stopCountdown();
    this._updateCountdown();
    this._countdownTimer = window.setInterval(() => this._updateCountdown(), 1000);
  }

  _updateCountdown() {
    const remaining = Math.max(0, Math.ceil((this._expiresAt - Date.now()) / 1000));
    if (remaining === 0) {
      this._hideQr();
      this._setStatus("QR expired. Generate a new one to try again.", true);
      return;
    }
    const minutes = Math.floor(remaining / 60);
    const seconds = String(remaining % 60).padStart(2, "0");
    this._setStatus(`Ready for scan - ${minutes}:${seconds}`, false);
  }

  _hideQr() {
    this._stopCountdown();
    this._expiresAt = null;
    this._image.removeAttribute("src");
    this._origin.textContent = "";
    this._qr.classList.remove("visible");
    this._cancel.hidden = true;
  }

  _stopCountdown() {
    if (this._countdownTimer) {
      window.clearInterval(this._countdownTimer);
      this._countdownTimer = null;
    }
  }

  _setStatus(message, isError) {
    this._status.textContent = message;
    this._status.classList.toggle("error", isError);
  }
}

if (!customElements.get("local-doorbell-pairing-card")) {
  customElements.define("local-doorbell-pairing-card", LocalDoorbellPairingCard);
}

class LocalDoorbellPairingPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._card = null;
  }

  connectedCallback() {
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
    this._card.hass = hass;
  }

  set narrow(value) {
    this.toggleAttribute("narrow", Boolean(value));
  }

  set route(value) {
    this._route = value;
  }

  set panel(value) {
    this._panel = value;
  }

  _render() {
    if (this._card) {
      return;
    }
    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          min-height: 100%;
          box-sizing: border-box;
          background: var(--primary-background-color);
        }
        main {
          box-sizing: border-box;
          width: min(100%, 760px);
          margin: 0 auto;
          padding: 24px 16px;
        }
        :host([narrow]) main { padding: 12px 8px; }
      </style>
      <main><local-doorbell-pairing-card></local-doorbell-pairing-card></main>`;
    this._card = this.shadowRoot.querySelector("local-doorbell-pairing-card");
    this._card.setConfig({ title: "Pair Doorbell", ttl_seconds: 900 });
    if (this._hass) {
      this._card.hass = this._hass;
    }
  }
}

// Built-in HA panels are resolved as `ha-panel-${component_name}`. Keep the
// Lovelace card reusable, but expose the matching full-page panel separately.
if (!customElements.get("ha-panel-local-doorbell-pairing-card")) {
  customElements.define(
    "ha-panel-local-doorbell-pairing-card",
    LocalDoorbellPairingPanel,
  );
}
if (!window.customCards.some((card) => card.type === "local-doorbell-pairing-card")) {
  window.customCards.push({
    type: "local-doorbell-pairing-card",
    name: "Local Doorbell Pairing",
    description: "Administrator-only local QR registration.",
    preview: false,
    documentationURL: "/local_doorbell/local-doorbell-call-card.js",
  });
}
