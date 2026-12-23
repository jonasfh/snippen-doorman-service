/**
 * Web Bluetooth (BLE) client for Snippen Doorman ESP32 & Gateway.
 *
 * Matches GATT server in firmware/micropython/ble_config.py and
 * snippen_doorman.ble.wifi_peripheral.
 */

export const SERVICE_UUID = '6e400001-b5a3-f393-e0a9-e50e24dcca9e';
export const CHAR_CONFIG_UUID = '6e400002-b5a3-f393-e0a9-e50e24dcca9e';
export const CHAR_STATUS_UUID = '6e400003-b5a3-f393-e0a9-e50e24dcca9e';
export const CHAR_COMMAND_UUID = '6e400004-b5a3-f393-e0a9-e50e24dcca9e';
export const CHAR_LOGS_UUID = '6e400005-b5a3-f393-e0a9-e50e24dcca9e';
export const DEVICE_NAME_PREFIX = 'Snippen';

export function isWebBluetoothSupported() {
  return (
    typeof navigator !== 'undefined' &&
    'bluetooth' in navigator &&
    typeof navigator.bluetooth.requestDevice === 'function'
  );
}

export function encodeJson(obj) {
  return new TextEncoder().encode(JSON.stringify(obj));
}

export function decodeJson(buffer) {
  if (typeof buffer === 'string') {
    return JSON.parse(buffer);
  }
  const text = new TextDecoder('utf-8').decode(buffer);
  return JSON.parse(text);
}

export class SnippenBLEClient extends EventTarget {
  constructor() {
    super();
    this.device = null;
    this.server = null;
    this.service = null;
    this.charConfig = null;
    this.charStatus = null;
    this.charCommand = null;
    this.charLogs = null;
    this.isConnected = false;
    this._pendingCommands = new Map();

    this._onDisconnectedBound = this._handleDisconnected.bind(this);
    this._onStatusNotificationBound = this._handleStatusNotification.bind(this);
    this._onCommandNotificationBound = this._handleCommandNotification.bind(this);
    this._onLogsNotificationBound = this._handleLogsNotification.bind(this);
  }

  async connect(options = {}) {
    if (!isWebBluetoothSupported()) {
      throw new Error(
        'Web Bluetooth støttes ikke i denne nettleseren. Bruk Chrome på Android, Edge/Chrome på PC/Mac, eller Bluefy på iOS.'
      );
    }

    if (this.isConnected) {
      return { deviceName: this.device.name, deviceId: this.device.id };
    }

    const reqOptions = options.acceptAllDevices
      ? { acceptAllDevices: true, optionalServices: [SERVICE_UUID] }
      : {
          filters: [{ namePrefix: DEVICE_NAME_PREFIX }, { services: [SERVICE_UUID] }],
          optionalServices: [SERVICE_UUID],
        };

    this.device = await navigator.bluetooth.requestDevice(reqOptions);
    this.device.addEventListener('gattserverdisconnected', this._onDisconnectedBound);

    this.server = await this.device.gatt.connect();
    this.service = await this.server.getPrimaryService(SERVICE_UUID);

    this.charConfig = await this.service.getCharacteristic(CHAR_CONFIG_UUID);
    this.charStatus = await this.service.getCharacteristic(CHAR_STATUS_UUID);
    this.charCommand = await this.service.getCharacteristic(CHAR_COMMAND_UUID);
    try {
      this.charLogs = await this.service.getCharacteristic(CHAR_LOGS_UUID);
      await this.charLogs.startNotifications();
      this.charLogs.addEventListener('characteristicvaluechanged', this._onLogsNotificationBound);
    } catch {
      this.charLogs = null;
    }

    await this.charStatus.startNotifications();
    this.charStatus.addEventListener('characteristicvaluechanged', this._onStatusNotificationBound);

    await this.charCommand.startNotifications();
    this.charCommand.addEventListener('characteristicvaluechanged', this._onCommandNotificationBound);

    this.isConnected = true;
    const info = { deviceName: this.device.name || 'Snippen-Doorman', deviceId: this.device.id };
    this.dispatchEvent(new CustomEvent('connected', { detail: info }));
    return info;
  }

  async disconnect() {
    if (this.device && this.device.gatt && this.device.gatt.connected) {
      this.device.gatt.disconnect();
    }
    this._cleanup();
  }

  async readConfig() {
    if (!this.charConfig) return {};
    const val = await this.charConfig.readValue();
    return decodeJson(val);
  }

  async writeConfig(cfgObj) {
    if (!this.charConfig) throw new Error('Config characteristic unavailable');
    await this.charConfig.writeValue(encodeJson(cfgObj));
  }

  async sendCommand(cmdName, payload = {}, timeoutMs = 15000) {
    if (!this.charCommand) throw new Error('Command characteristic unavailable');
    const body = Object.assign({ cmd: cmdName }, payload);
    return new Promise((resolve, reject) => {
      const timeoutId = setTimeout(() => {
        this._pendingCommands.delete(cmdName);
        reject(new Error(`Kommando ${cmdName} fikk tidsavbrudd`));
      }, timeoutMs);
      this._pendingCommands.set(cmdName, { resolve, reject, timeoutId });
      this.charCommand.writeValue(encodeJson(body)).catch((err) => {
        clearTimeout(timeoutId);
        this._pendingCommands.delete(cmdName);
        reject(err);
      });
    });
  }

  _handleDisconnected() {
    const name = this.device ? this.device.name : 'Snippen-Doorman';
    this._cleanup();
    this.dispatchEvent(new CustomEvent('disconnected', { detail: { deviceName: name } }));
  }

  _cleanup() {
    this.isConnected = false;
    for (const entry of this._pendingCommands.values()) {
      clearTimeout(entry.timeoutId);
      entry.reject(new Error('Bluetooth frakoblet'));
    }
    this._pendingCommands.clear();
  }

  _handleStatusNotification(event) {
    try {
      const data = decodeJson(event.target.value);
      this.dispatchEvent(new CustomEvent('status', { detail: data }));
    } catch {
      // ignore malformed
    }
  }

  _handleCommandNotification(event) {
    try {
      const data = decodeJson(event.target.value);
      const pending = this._pendingCommands.get(data.cmd);
      if (pending) {
        clearTimeout(pending.timeoutId);
        this._pendingCommands.delete(data.cmd);
        pending.resolve(data);
      }
    } catch {
      // ignore malformed
    }
  }

  _handleLogsNotification(event) {
    const text = new TextDecoder('utf-8').decode(event.target.value);
    this.dispatchEvent(new CustomEvent('log', { detail: text }));
  }
}
