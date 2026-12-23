import { SnippenBLEClient, isWebBluetoothSupported } from './ble.js';

const bleClient = new SnippenBLEClient();

const el = {
  simMode: document.getElementById('sim-mode'),
  acceptAll: document.getElementById('accept-all-devices'),
  btnConnect: document.getElementById('btn-connect'),
  btnDisconnect: document.getElementById('btn-disconnect'),
  statusPill: document.getElementById('status-pill'),
  statusLabel: document.getElementById('status-label'),
  feedback: document.getElementById('feedback'),
  liveStatusCard: document.getElementById('live-status-card'),
  liveStatusGrid: document.getElementById('live-status-grid'),
  btnRefreshStatus: document.getElementById('btn-refresh-status'),
  btnFetchLogs: document.getElementById('btn-fetch-logs'),
  logsOutput: document.getElementById('logs-output'),
  wifiCard: document.getElementById('wifi-card'),
  btnScanWifi: document.getElementById('btn-scan-wifi'),
  wifiList: document.getElementById('wifi-list'),
  wifiSsid: document.getElementById('wifi-ssid'),
  wifiPassword: document.getElementById('wifi-password'),
  btnConnectWifi: document.getElementById('btn-connect-wifi'),
  doormanCard: document.getElementById('doorman-card'),
  apiBaseUrl: document.getElementById('api-base-url'),
  apiToken: document.getElementById('api-token'),
  lockId: document.getElementById('lock-id'),
  syncIntervalSec: document.getElementById('sync-interval-sec'),
  locksList: document.getElementById('locks-list'),
  newLockName: document.getElementById('new-lock-name'),
  newLockMac: document.getElementById('new-lock-mac'),
  newLockKey: document.getElementById('new-lock-key'),
  newLockSlot: document.getElementById('new-lock-slot'),
  btnAddLock: document.getElementById('btn-add-lock'),
  btnSaveDoorman: document.getElementById('btn-save-doorman'),
  dashboardCard: document.getElementById('dashboard-card'),
};

let currentLocks = [];
let simConnected = false;

function showFeedback(msg, type = 'info') {
  el.feedback.textContent = msg;
  el.feedback.className = `feedback-banner ${type}`;
  el.feedback.style.display = 'block';
}

function setConnectedUI(connected, label = 'Tilkoblet') {
  el.statusLabel.textContent = connected ? label : 'Frakoblet';
  el.statusPill.classList.toggle('connected', connected);
  el.btnConnect.style.display = connected ? 'none' : 'block';
  el.btnDisconnect.style.display = connected ? 'block' : 'none';
  el.liveStatusCard.style.display = connected ? 'block' : 'none';
  el.wifiCard.style.display = connected ? 'block' : 'none';
  el.doormanCard.style.display = connected ? 'block' : 'none';
}

function renderLocks() {
  el.locksList.innerHTML = '';
  currentLocks.forEach((lk, idx) => {
    const row = document.createElement('div');
    row.style.cssText = 'display:flex;justify-content:space-between;align-items:center;padding:0.65rem 0.75rem;background:var(--input-bg);color:var(--text);border-radius:8px;border:1px solid var(--card-border);';
    const infoDiv = document.createElement('div');
    const titleStrong = document.createElement('strong');
    titleStrong.textContent = lk.name || 'Lås';
    const br = document.createElement('br');
    const detailSmall = document.createElement('small');
    detailSmall.style.color = 'var(--text-muted)';
    detailSmall.textContent = `${lk.ble_mac} (slot ${lk.key_slot ?? 1})`;
    infoDiv.appendChild(titleStrong);
    infoDiv.appendChild(br);
    infoDiv.appendChild(detailSmall);
    row.appendChild(infoDiv);
    const delBtn = document.createElement('button');
    delBtn.className = 'btn btn-danger';
    delBtn.style.cssText = 'width:auto;padding:0.25rem 0.6rem;font-size:0.8rem;';
    delBtn.textContent = 'Fjern';
    delBtn.onclick = () => {
      currentLocks.splice(idx, 1);
      renderLocks();
    };
    row.appendChild(delBtn);
    el.locksList.appendChild(row);
  });
}

function applyConfigToForm(cfg) {
  if (!cfg) return;
  if (cfg.wifi_ssid !== undefined) el.wifiSsid.value = cfg.wifi_ssid;
  if (cfg.snippen_api_base_url !== undefined) el.apiBaseUrl.value = cfg.snippen_api_base_url;
  if (cfg.lock_id !== undefined) el.lockId.value = cfg.lock_id;
  if (cfg.sync_interval_sec !== undefined) el.syncIntervalSec.value = cfg.sync_interval_sec;
  if (Array.isArray(cfg.locks)) {
    currentLocks = cfg.locks;
    renderLocks();
  }
}

function renderStatus(st) {
  el.liveStatusGrid.innerHTML = '';

  const rows = [
    ['Firmware:', st.version || 'ukjent'],
    ['WiFi:', st.wifi_connected ? `Tilkoblet (${st.ip || ''})` : 'Ikke tilkoblet'],
    ['Lock ID:', `${st.lock_id || '(ikke satt)'} | Låser: ${st.locks_count ?? currentLocks.length}`],
  ];

  rows.forEach(([label, value]) => {
    const line = document.createElement('div');
    const strong = document.createElement('strong');
    strong.textContent = label;
    line.appendChild(strong);
    line.appendChild(document.createTextNode(` ${value}`));
    el.liveStatusGrid.appendChild(line);
  });
}

el.btnConnect.addEventListener('click', async () => {
  if (el.simMode.checked) {
    simConnected = true;
    setConnectedUI(true, 'Simulator (ESP32)');
    applyConfigToForm({
      wifi_ssid: 'Snippen-Demo',
      snippen_api_base_url: 'https://vestreholmensameie.no/wp-json/snippen/v1',
      lock_id: 'grendehuset-hoveddor',
      locks: [{ name: 'Hoveddør', ble_mac: 'AA:BB:CC:DD:EE:FF', offline_key: '01****ef', key_slot: 1 }],
    });
    renderStatus({ version: '0.27.0', wifi_connected: true, ip: '192.168.1.42', lock_id: 'grendehuset-hoveddor', locks_count: 1 });
    showFeedback('Koblet til ESP32 Simulator.', 'success');
    return;
  }

  if (!isWebBluetoothSupported()) {
    showFeedback('Web Bluetooth støttes ikke i denne nettleseren.', 'error');
    return;
  }

  try {
    const info = await bleClient.connect({ acceptAllDevices: el.acceptAll.checked });
    setConnectedUI(true, info.deviceName);
    const cfg = await bleClient.readConfig();
    applyConfigToForm(cfg);
    const st = await bleClient.sendCommand('GET_STATUS');
    renderStatus(st);
    showFeedback(`Tilkoblet ${info.deviceName}`, 'success');
  } catch (err) {
    showFeedback(`Tilkobling feilet: ${err.message}`, 'error');
  }
});

el.btnDisconnect.addEventListener('click', async () => {
  if (simConnected) {
    simConnected = false;
    setConnectedUI(false);
    return;
  }
  await bleClient.disconnect();
  setConnectedUI(false);
});

el.btnRefreshStatus.addEventListener('click', async () => {
  if (simConnected) {
    renderStatus({ version: '0.27.0', wifi_connected: true, ip: '192.168.1.42', lock_id: el.lockId.value, locks_count: currentLocks.length });
    return;
  }
  try {
    const st = await bleClient.sendCommand('GET_STATUS');
    renderStatus(st);
  } catch (err) {
    showFeedback(`Feil ved henting av status: ${err.message}`, 'error');
  }
});

el.btnFetchLogs.addEventListener('click', async () => {
  el.logsOutput.style.display = 'block';
  if (simConnected) {
    el.logsOutput.textContent = '[sim] Boot OK\n[sim] WiFi connected\n[sim] Sync completed';
    return;
  }
  try {
    const res = await bleClient.sendCommand('GET_LOGS');
    el.logsOutput.textContent = (res.lines || []).join('\n');
  } catch (err) {
    showFeedback(`Feil ved henting av logger: ${err.message}`, 'error');
  }
});

el.btnScanWifi.addEventListener('click', async () => {
  if (simConnected) {
    el.wifiList.innerHTML = '<button class="btn btn-secondary" type="button">Snippen-Demo (-48 dBm)</button>';
    return;
  }
  el.btnScanWifi.disabled = true;
  el.btnScanWifi.textContent = 'Skanner...';
  showFeedback('Skanner etter 2.4 GHz WiFi-nettverk...', 'info');
  try {
    const res = await bleClient.sendCommand('SCAN_WIFI');
    el.wifiList.innerHTML = '';
    (res.networks || []).forEach((net) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-secondary';
      btn.style.marginBottom = '0.35rem';
      btn.textContent = `${net.ssid} (${net.rssi} dBm)`;
      btn.onclick = () => { el.wifiSsid.value = net.ssid; };
      el.wifiList.appendChild(btn);
    });
    showFeedback(`Fant ${(res.networks || []).length} WiFi-nettverk.`, 'success');
  } catch (err) {
    showFeedback(`WiFi-skann feilet: ${err.message}`, 'error');
  } finally {
    el.btnScanWifi.disabled = false;
    el.btnScanWifi.textContent = 'Skann WiFi-nettverk';
  }
});

el.btnConnectWifi.addEventListener('click', async () => {
  const ssid = el.wifiSsid.value.trim();
  const password = el.wifiPassword.value;
  if (!ssid) {
    showFeedback('Skriv inn SSID først.', 'error');
    return;
  }
  if (simConnected) {
    showFeedback(`Simulator: WiFi '${ssid}' lagret.`, 'success');
    return;
  }
  el.btnConnectWifi.disabled = true;
  el.btnConnectWifi.textContent = 'Tester & lagrer...';
  showFeedback(`Tester WiFi-tilkobling til '${ssid}'...`, 'info');
  try {
    const res = await bleClient.sendCommand('TEST_WIFI', { ssid, password }, 20000);
    if (res.connected) {
      await bleClient.writeConfig({ wifi_ssid: ssid, wifi_password: password });
      showFeedback(`WiFi tilkoblet (${res.ip}) og lagret!`, 'success');
      try {
        const st = await bleClient.sendCommand('GET_STATUS');
        renderStatus(st);
      } catch {
        // ignore status refresh error
      }
    } else {
      showFeedback(`WiFi-test feilet: ${res.message || 'ukjent feil'}`, 'error');
    }
  } catch (err) {
    showFeedback(`WiFi-oppsett feilet: ${err.message}`, 'error');
  } finally {
    el.btnConnectWifi.disabled = false;
    el.btnConnectWifi.textContent = 'Test & Lagre WiFi';
  }
});

el.btnAddLock.addEventListener('click', () => {
  const name = el.newLockName.value.trim() || 'Dør';
  const mac = el.newLockMac.value.trim().toUpperCase();
  const key = el.newLockKey.value.trim();
  const slot = parseInt(el.newLockSlot.value || '1', 10);
  if (!mac || key.length !== 32) {
    showFeedback('Oppgi gyldig MAC-adresse og 32-tegns hex offline key.', 'error');
    return;
  }
  currentLocks.push({ name, ble_mac: mac, offline_key: key, key_slot: slot });
  el.newLockName.value = '';
  el.newLockMac.value = '';
  el.newLockKey.value = '';
  renderLocks();
});

el.btnSaveDoorman.addEventListener('click', async () => {
  const payload = {
    snippen_api_base_url: el.apiBaseUrl.value.trim(),
    snippen_api_token: el.apiToken.value.trim(),
    lock_id: el.lockId.value.trim(),
    sync_interval_sec: Math.max(10, parseInt(el.syncIntervalSec.value || '300', 10)),
    locks: currentLocks,
  };
  if (simConnected) {
    showFeedback('Simulator: Doorman-konfigurasjon lagret.', 'success');
    return;
  }
  el.btnSaveDoorman.disabled = true;
  el.btnSaveDoorman.textContent = 'Lagrer...';
  showFeedback('Lagrer Doorman-konfigurasjon på ESP32...', 'info');
  try {
    await bleClient.writeConfig(payload);
    showFeedback('Doorman-konfigurasjon lagret på ESP32!', 'success');
  } catch (err) {
    showFeedback(`Lagring feilet: ${err.message}`, 'error');
  } finally {
    el.btnSaveDoorman.disabled = false;
    el.btnSaveDoorman.textContent = 'Lagre Doorman-konfigurasjon';
  }
});

bleClient.addEventListener('log', (e) => {
  el.logsOutput.style.display = 'block';
  el.logsOutput.textContent += `\n${e.detail}`;
});
