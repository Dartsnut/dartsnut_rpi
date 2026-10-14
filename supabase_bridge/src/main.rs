use anyhow::{Context, Result};
use chrono::Utc;
use reqwest::blocking::Client;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::env;
use std::fs;
use std::io::ErrorKind;
use std::io::{BufRead, BufReader, Write};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::os::unix::net::UnixStream;
use std::process::Command;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};
use tungstenite::stream::MaybeTlsStream;
use tungstenite::{client_tls, Message};
use url::Url;

const EMBEDDED_SUPABASE_URL: Option<&str> = option_env!("DARTSNUT_EMBEDDED_SUPABASE_URL");
const EMBEDDED_SUPABASE_KEY: Option<&str> = option_env!("DARTSNUT_EMBEDDED_SUPABASE_KEY");

#[derive(Debug, Deserialize)]
struct BridgeMessage {
    kind: String,
    payload: Value,
    #[serde(default)]
    source: Option<String>,
    #[serde(default)]
    r#ref: Option<String>,
    #[serde(default)]
    full: Option<bool>,
    #[serde(default)]
    user_id: Option<String>,
}

#[derive(Debug, Serialize)]
struct OutMessage<'a> {
    kind: &'a str,
    payload: Value,
}

#[derive(Clone)]
struct SupabaseConfig {
    url: String,
    key: String,
    device_id: String,
    // Python supplies this only when /boot/serial.txt exists.
    local_serial: Option<String>,
}

#[derive(Clone, Default)]
struct RestProbeSnapshot {
    latency_ms: Option<u64>,
    probe_ok: bool,
}

#[derive(Clone, Default)]
struct ProbeState {
    snapshot: RestProbeSnapshot,
    last_outbound_at: Option<Instant>,
}

const PROBE_INTERVAL_SECS: u64 = 60;

/// Max time a single write to the Python unix socket may block before the writer
/// thread gives up and exits for respawn. Bounds the head-of-line stall.
const WRITE_TIMEOUT_SECS: u64 = 15;

/// Bounded outbound queue depth. Snapshots are latest-wins on the Python side, so a
/// small buffer is enough; when full, `send_msg` drops rather than blocks the reader.
const OUT_CHANNEL_CAPACITY: usize = 256;
const REALTIME_CONNECT_TIMEOUT_SECS: u64 = 10;
static REALTIME_DNS_RESOLUTION_IN_FLIGHT: AtomicBool = AtomicBool::new(false);

fn record_outbound_success(state: &mut ProbeState, latency_ms: u64) {
    state.snapshot = RestProbeSnapshot {
        latency_ms: Some(latency_ms),
        probe_ok: true,
    };
    state.last_outbound_at = Some(Instant::now());
}

fn record_outbound_failure(state: &mut ProbeState) {
    state.snapshot.probe_ok = false;
    state.snapshot.latency_ms = None;
}

fn outbound_within_idle_window(state: &ProbeState, idle: Duration) -> bool {
    state.last_outbound_at.is_some_and(|t| t.elapsed() < idle)
}

fn device_updated_at_iso_timestamp() -> String {
    Utc::now().to_rfc3339()
}

fn parse_socket_path() -> String {
    for arg in env::args() {
        if let Some(path) = arg.strip_prefix("--socket-path=") {
            return path.to_string();
        }
    }
    env::var("DARTSNUT_SUPABASE_SOCKET")
        .unwrap_or_else(|_| "/tmp/dartsnut-supabase-sync.sock".to_string())
}

fn load_supabase_config() -> Result<SupabaseConfig> {
    let url = env::var("SUPABASE_URL")
        .ok()
        .filter(|v| !v.trim().is_empty())
        .or_else(|| EMBEDDED_SUPABASE_URL.map(str::to_string))
        .context("missing SUPABASE_URL (runtime env or embedded compile-time value)")?;
    let key = env::var("SUPABASE_KEY")
        .or_else(|_| env::var("SUPABASE_ANON_KEY"))
        .or_else(|_| env::var("SUPABASE_PUBLISHABLE_KEY"))
        .ok()
        .filter(|v| !v.trim().is_empty())
        .or_else(|| EMBEDDED_SUPABASE_KEY.map(str::to_string))
        .context(
            "missing SUPABASE_KEY/SUPABASE_ANON_KEY (runtime env or embedded compile-time value)",
        )?;
    let device_id = env::var("DARTSNUT_SUPABASE_DEVICE_ID")
        .ok()
        .or_else(|| env::var("SUPABASE_DEVICE_ID").ok())
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| {
            resolve_device_id().unwrap_or_else(|e| {
                eprintln!("bridge: failed to resolve BLE device_id: {e}");
                "UNKNOWN-DEVICE".to_string()
            })
        });
    let local_serial = env::var("DARTSNUT_SUPABASE_LOCAL_SERIAL")
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty());
    Ok(SupabaseConfig {
        url,
        key,
        device_id,
        local_serial,
    })
}

fn normalize_mac(value: &str) -> Option<String> {
    let trimmed = value.trim();
    let parts: Vec<&str> = trimmed.split(':').collect();
    if parts.len() != 6 {
        return None;
    }
    for p in &parts {
        if p.len() != 2 || !p.chars().all(|c| c.is_ascii_hexdigit()) {
            return None;
        }
    }
    Some(parts.join(":").to_ascii_uppercase())
}

fn parse_first_mac_from_output(output: &str) -> Option<String> {
    for token in output.split_whitespace() {
        let cleaned = token.trim_matches(|c: char| !c.is_ascii_hexdigit() && c != ':');
        if let Some(mac) = normalize_mac(cleaned) {
            return Some(mac);
        }
    }
    None
}

fn resolve_device_id() -> Result<String> {
    let bt_dir = "/sys/class/bluetooth";
    if let Ok(entries) = fs::read_dir(bt_dir) {
        let mut names: Vec<String> = entries
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().to_string())
            .filter(|name| name.starts_with("hci"))
            .collect();
        names.sort();
        for name in names {
            let path = format!("{bt_dir}/{name}/address");
            if let Ok(raw) = fs::read_to_string(&path) {
                if let Some(mac) = normalize_mac(&raw) {
                    return Ok(mac);
                }
            }
        }
    }

    for cmd in [("hciconfig", vec!["-a"]), ("bluetoothctl", vec!["list"])] {
        if let Ok(out) = Command::new(cmd.0).args(cmd.1).output() {
            if out.status.success() {
                if let Ok(stdout) = String::from_utf8(out.stdout) {
                    if let Some(mac) = parse_first_mac_from_output(&stdout) {
                        return Ok(mac);
                    }
                }
            }
        }
    }

    Err(anyhow::anyhow!("no BLE adapter MAC found"))
}

/// Outbound messages to the Python side are funneled through a bounded channel and
/// written by a single dedicated thread (see `main`). This decouples the realtime
/// reader from the blocking unix-socket write: if Python stalls and the pipe fills,
/// the reader keeps draining the websocket (so it still observes disconnects and
/// reconnects) instead of blocking inside `write_all` and wedging the connection.
type OutSender = mpsc::SyncSender<String>;

fn send_msg(out: &OutSender, kind: &str, payload: Value) -> Result<()> {
    let msg = OutMessage { kind, payload };
    let line = serde_json::to_string(&msg)? + "\n";
    match out.try_send(line) {
        Ok(()) => Ok(()),
        // Channel full: the writer thread can't keep up because Python isn't draining.
        // Drop this message rather than block; the reader must stay responsive. The
        // writer thread's own write timeout is what ultimately forces a respawn.
        Err(mpsc::TrySendError::Full(_)) => Err(anyhow::anyhow!(
            "unix writer channel full; dropped {kind} message"
        )),
        Err(mpsc::TrySendError::Disconnected(_)) => {
            Err(anyhow::anyhow!("unix writer channel disconnected"))
        }
    }
}

const SOURCE_SUPABASE_BRIDGE: &str = "supabase_bridge";
const SOURCE_SUPABASE_BRIDGE_INIT: &str = "supabase_bridge_init";
const SOURCE_SUPABASE_BRIDGE_HEARTBEAT: &str = "supabase_bridge_heartbeat";

fn rpc_apply_patch(
    client: &Client,
    cfg: &SupabaseConfig,
    patch: Value,
    full: bool,
    source_override: Option<&str>,
    user_id: Option<&str>,
) -> Result<()> {
    let patch_obj = match patch {
        Value::Object(obj) => obj,
        other => {
            let mut obj = serde_json::Map::new();
            obj.insert("raw_payload".to_string(), other);
            obj
        }
    };
    // Games array merge is handled in Postgres (merge_games_array_by_id).
    let url = rpc_patch_url(cfg);
    let source = source_override
        .map(str::trim)
        .filter(|v| !v.is_empty())
        .unwrap_or(SOURCE_SUPABASE_BRIDGE);
    client
        .post(url)
        .header("apikey", &cfg.key)
        .header("Authorization", format!("Bearer {}", cfg.key))
        .header("Content-Type", "application/json")
        .header("Prefer", "return=representation")
        .json(&json!({
            "p_device_id": cfg.device_id,
            "p_patch": Value::Object(patch_obj),
            "p_full": full,
            "p_source": source,
            "p_user_id": user_id,
        }))
        .send()?
        .error_for_status()?;
    Ok(())
}

fn rpc_patch_url(cfg: &SupabaseConfig) -> String {
    format!(
        "{}/rest/v1/rpc/apply_remote_device_patch_v3",
        cfg.url.trim_end_matches('/')
    )
}

/// The reset endpoint is deliberately a different function from every patch RPC:
/// `public.reset_remote_device` takes only a device id, so callers cannot supply
/// games, pages, a source, or a full-state flag.
fn rpc_reset_url(cfg: &SupabaseConfig) -> String {
    format!(
        "{}/rest/v1/rpc/reset_remote_device",
        cfg.url.trim_end_matches('/')
    )
}

fn rpc_reset_device(client: &Client, cfg: &SupabaseConfig) -> Result<()> {
    client
        .post(rpc_reset_url(cfg))
        .header("apikey", &cfg.key)
        .header("Authorization", format!("Bearer {}", cfg.key))
        .header("Content-Type", "application/json")
        .header("Prefer", "return=representation")
        .json(&json!({
            "p_device_id": cfg.device_id,
        }))
        .send()?
        .error_for_status()?;
    Ok(())
}

fn rpc_apply_patch_recorded(
    client: &Client,
    cfg: &SupabaseConfig,
    patch: Value,
    full: bool,
    source_override: Option<&str>,
    user_id: Option<&str>,
    rpc_lock: &Arc<Mutex<()>>,
    probe_state: &Arc<Mutex<ProbeState>>,
) -> Result<()> {
    let _guard = rpc_lock
        .lock()
        .map_err(|_| anyhow::anyhow!("rpc apply lock poisoned"))?;
    let started = Instant::now();
    let result = rpc_apply_patch(client, cfg, patch, full, source_override, user_id);
    let elapsed_ms = started.elapsed().as_millis() as u64;
    if let Ok(mut state) = probe_state.lock() {
        match &result {
            Ok(()) => record_outbound_success(&mut state, elapsed_ms),
            Err(_) => record_outbound_failure(&mut state),
        }
    }
    result
}

/// Mirrors `rpc_apply_patch_recorded`: takes the same RPC serialisation lock so a
/// reset cannot interleave with a concurrent patch, and feeds the same probe
/// accounting so a successful reset also refreshes the REST latency snapshot.
fn rpc_reset_device_recorded(
    client: &Client,
    cfg: &SupabaseConfig,
    rpc_lock: &Arc<Mutex<()>>,
    probe_state: &Arc<Mutex<ProbeState>>,
) -> Result<()> {
    let _guard = rpc_lock
        .lock()
        .map_err(|_| anyhow::anyhow!("rpc apply lock poisoned"))?;
    let started = Instant::now();
    let result = rpc_reset_device(client, cfg);
    let elapsed_ms = started.elapsed().as_millis() as u64;
    if let Ok(mut state) = probe_state.lock() {
        match &result {
            Ok(()) => record_outbound_success(&mut state, elapsed_ms),
            Err(_) => record_outbound_failure(&mut state),
        }
    }
    result
}

/// Reports an outbound RPC outcome back over the socket, correlated by `ref`.
/// Shared by every dispatch arm so the ack/error wire shape stays in one place.
fn send_rpc_result(writer: &OutSender, write_ref: &str, result: &Result<()>) {
    match result {
        Ok(()) => {
            let _ = send_msg(writer, "ack", json!({"ref": write_ref}));
        }
        Err(e) => {
            let _ = send_msg(
                writer,
                "error",
                json!({
                    "ref": write_ref,
                    "message": e.to_string(),
                }),
            );
        }
    }
}

fn remote_devices_query_url(cfg: &SupabaseConfig, select: &str) -> Result<Url> {
    let mut url = Url::parse(&format!(
        "{}/rest/v1/remote_devices",
        cfg.url.trim_end_matches('/')
    ))
    .context("invalid remote_devices url")?;
    url.query_pairs_mut()
        .append_pair("select", select)
        .append_pair("device_id", &format!("eq.{}", cfg.device_id))
        .append_pair("limit", "1");
    Ok(url)
}

fn probe_idle_device_updated_at_write(
    client: &Client,
    cfg: &SupabaseConfig,
    rpc_lock: &Arc<Mutex<()>>,
    probe_state: &Arc<Mutex<ProbeState>>,
    user_id: Option<&str>,
) -> RestProbeSnapshot {
    let cached_latency_ms = probe_state.lock().ok().and_then(|s| s.snapshot.latency_ms);
    let mut patch = json!({
        "device_updated_at": device_updated_at_iso_timestamp(),
    });
    if let Some(ms) = cached_latency_ms {
        if let Some(obj) = patch.as_object_mut() {
            obj.insert("latency".to_string(), json!(ms));
        }
    }
    let _ = rpc_apply_patch_recorded(
        client,
        cfg,
        patch,
        false,
        Some(SOURCE_SUPABASE_BRIDGE_HEARTBEAT),
        user_id,
        rpc_lock,
        probe_state,
    );
    probe_state
        .lock()
        .map(|s| s.snapshot.clone())
        .unwrap_or_default()
}

fn run_probe_tick(
    client: &Client,
    cfg: &SupabaseConfig,
    rpc_lock: &Arc<Mutex<()>>,
    probe_state: &Arc<Mutex<ProbeState>>,
    user_id: Option<&str>,
) -> RestProbeSnapshot {
    let idle = Duration::from_secs(PROBE_INTERVAL_SECS);
    if let Ok(state) = probe_state.lock() {
        if outbound_within_idle_window(&state, idle) {
            return state.snapshot.clone();
        }
    }
    probe_idle_device_updated_at_write(client, cfg, rpc_lock, probe_state, user_id)
}

fn send_bridge_health(writer: &OutSender, state: &str, probe: &RestProbeSnapshot) {
    let mut payload = json!({ "state": state });
    if let Some(obj) = payload.as_object_mut() {
        obj.insert("rest_probe_ok".to_string(), json!(probe.probe_ok));
        if let Some(ms) = probe.latency_ms {
            obj.insert("rest_latency_ms".to_string(), json!(ms));
        }
    }
    let _ = send_msg(writer, "bridge_health", payload);
}

fn remote_device_exists(client: &Client, cfg: &SupabaseConfig) -> Result<bool> {
    let url = remote_devices_query_url(cfg, "device_id")?;
    let response = client
        .get(url)
        .header("apikey", &cfg.key)
        .header("Authorization", format!("Bearer {}", cfg.key))
        .send()?;
    let rows: Vec<Value> = response.error_for_status()?.json()?;
    Ok(!rows.is_empty())
}

fn run_rest_probe_loop(
    writer: OutSender,
    cfg: SupabaseConfig,
    wake_rx: mpsc::Receiver<()>,
    realtime_connected: Arc<AtomicBool>,
    probe_state: Arc<Mutex<ProbeState>>,
    rpc_apply_lock: Arc<Mutex<()>>,
    probe_in_flight: Arc<AtomicBool>,
    current_user_id: Arc<Mutex<Option<String>>>,
) {
    let client = match Client::builder().timeout(Duration::from_secs(3)).build() {
        Ok(c) => c,
        Err(e) => {
            eprintln!("bridge: failed to build probe http client: {e}");
            return;
        }
    };

    loop {
        let _ = wake_rx.recv_timeout(Duration::from_secs(PROBE_INTERVAL_SECS));
        if probe_in_flight.swap(true, Ordering::AcqRel) {
            continue;
        }
        let user_id = current_user_id.lock().ok().and_then(|v| v.clone());
        let snapshot = run_probe_tick(
            &client,
            &cfg,
            &rpc_apply_lock,
            &probe_state,
            user_id.as_deref(),
        );
        let ws_state = if realtime_connected.load(Ordering::Relaxed) {
            "connected"
        } else {
            "disconnected"
        };
        send_bridge_health(&writer, ws_state, &snapshot);
        probe_in_flight.store(false, Ordering::Release);
    }
}

fn initial_identity_patch(patch: &Value) -> Option<Value> {
    let info = patch.get("device_info")?.as_object()?;
    let mut identity = Map::new();
    for key in ["id", "sn"] {
        if let Some(value) = info.get(key) {
            if !value.is_null() {
                identity.insert(key.to_string(), value.clone());
            }
        }
    }
    if identity.is_empty() {
        None
    } else {
        Some(json!({"device_info": Value::Object(identity)}))
    }
}
fn apply_initial_state_with_retry(
    client: &Client,
    cfg: &SupabaseConfig,
    patch: Value,
    rpc_lock: &Arc<Mutex<()>>,
    probe_state: &Arc<Mutex<ProbeState>>,
    user_id: Option<&str>,
) -> Result<()> {
    let max_attempts = 8u32;
    let mut backoff_seconds = 1u64;
    let mut last_err: Option<anyhow::Error> = None;

    for attempt in 1..=max_attempts {
        match remote_device_exists(client, cfg) {
            Ok(false) => {
                match rpc_apply_patch_recorded(
                    client,
                    cfg,
                    patch.clone(),
                    true,
                    None,
                    user_id,
                    rpc_lock,
                    probe_state,
                ) {
                    Ok(()) => return Ok(()),
                    Err(e) => {
                        eprintln!(
                            "bridge: initial full state write failed (attempt {attempt}/{max_attempts}): {e}"
                        );
                        last_err = Some(e);
                    }
                }
            }
            Ok(true) => {
                if let Some(identity_patch) = initial_identity_patch(&patch) {
                    match rpc_apply_patch_recorded(
                        client,
                        cfg,
                        identity_patch,
                        false,
                        Some(SOURCE_SUPABASE_BRIDGE_INIT),
                        user_id,
                        rpc_lock,
                        probe_state,
                    ) {
                        Ok(()) => return Ok(()),
                        Err(e) => {
                            eprintln!(
                                "bridge: initial identity patch failed (attempt {attempt}/{max_attempts}): {e}"
                            );
                            last_err = Some(e);
                        }
                    }
                } else {
                    return Ok(());
                }
            }
            Err(e) => {
                // An unknown existence result is not an absent row. Writing the
                // full local state here would replace the remote row — pages,
                // games and settings — on a single transient lookup failure.
                // Retry the probe instead and wait for a definitive answer.
                eprintln!(
                    "bridge: remote row lookup failed (attempt {attempt}/{max_attempts}): {e}; deferring initial state write"
                );
                last_err = Some(e);
            }
        }

        if attempt < max_attempts {
            thread::sleep(Duration::from_secs(backoff_seconds));
            backoff_seconds = (backoff_seconds * 2).min(30);
        }
    }

    match last_err {
        Some(e) => Err(e),
        None => Err(anyhow::anyhow!(
            "failed to apply initial state for unknown reason after retries"
        )),
    }
}

fn build_realtime_ws_url(cfg: &SupabaseConfig) -> Result<Url> {
    let mut base = Url::parse(&cfg.url).context("invalid SUPABASE_URL")?;
    let scheme = match base.scheme() {
        "https" => "wss",
        "http" => "ws",
        other => {
            return Err(anyhow::anyhow!(
                "unsupported supabase url scheme: {}",
                other
            ))
        }
    };
    base.set_scheme(scheme)
        .map_err(|_| anyhow::anyhow!("failed to set websocket scheme"))?;
    base.set_path("/realtime/v1/websocket");
    base.set_query(Some(&format!("apikey={}&vsn=1.0.0", cfg.key)));
    Ok(base)
}

fn set_ws_read_timeout(
    stream: &mut tungstenite::WebSocket<MaybeTlsStream<std::net::TcpStream>>,
    timeout: Option<Duration>,
) {
    match stream.get_mut() {
        MaybeTlsStream::Plain(s) => {
            let _ = s.set_read_timeout(timeout);
        }
        MaybeTlsStream::Rustls(s) => {
            let _ = s.get_mut().set_read_timeout(timeout);
        }
        _ => {}
    }
}

fn extract_record_from_payload(payload: &Value) -> Option<&Value> {
    payload
        .get("record")
        .or_else(|| payload.get("new"))
        .or_else(|| payload.get("data").and_then(|d| d.get("record")))
        .or_else(|| payload.get("data").and_then(|d| d.get("new")))
}

fn build_config_payload(record: &Value, state: &Value) -> Value {
    let mut payload = match state.as_object() {
        Some(obj) => Value::Object(obj.clone()),
        None => json!({}),
    };

    if let Some(obj) = payload.as_object_mut() {
        if let Some(updated_at) = record.get("updated_at").and_then(|v| v.as_str()) {
            obj.insert(
                "updated_at".to_string(),
                Value::String(updated_at.to_string()),
            );
        }
        if let Some(source) = record.get("last_update_source").and_then(|v| v.as_str()) {
            obj.insert(
                "last_update_source".to_string(),
                Value::String(source.to_string()),
            );
        }
    }

    payload
}

fn is_reset_confirmation_state(state: &Value) -> bool {
    let obj = match state.as_object() {
        Some(v) => v,
        None => return false,
    };
    if obj.get("ip_address").and_then(|v| v.as_str()) != Some("") {
        return false;
    }
    if let Some(ssid) = obj.get("ssid") {
        if ssid.as_str() != Some("") {
            return false;
        }
    }
    if let Some(pages) = obj.get("pages") {
        if pages.as_array().map_or(true, |a| !a.is_empty()) {
            return false;
        }
    }
    if let Some(games) = obj.get("games") {
        if games.as_array().map_or(true, |a| !a.is_empty()) {
            return false;
        }
    }
    let dim_window = match obj.get("dim_window").and_then(|v| v.as_object()) {
        Some(v) => v,
        None => return false,
    };
    !dim_window
        .get("dim_window_enabled")
        .and_then(|v| v.as_bool())
        .unwrap_or(false)
}

fn is_game_state_payload(state: &Value) -> bool {
    state.get("games").and_then(|v| v.as_array()).is_some()
}

fn device_identity_mismatch(state: &Value, device_id: &str, local_serial: Option<&str>) -> bool {
    let expected_id = normalize_mac(device_id);
    let info = state.get("device_info").and_then(Value::as_object);
    let Some(info) = info else {
        return expected_id.is_some() || local_serial.is_some();
    };

    if let Some(expected_id) = expected_id {
        let remote_id = info.get("id").and_then(Value::as_str).unwrap_or("").trim();
        if remote_id != expected_id {
            return true;
        }
    }
    if let Some(expected_serial) = local_serial {
        let remote_serial = info
            .get("sn")
            .or_else(|| info.get("serial"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if remote_serial != expected_serial {
            return true;
        }
    }
    false
}

fn should_filter_bridge_echo(
    source: &str,
    state: &Value,
    device_id: &str,
    local_serial: Option<&str>,
) -> bool {
    if source == SOURCE_SUPABASE_BRIDGE_HEARTBEAT {
        return !device_identity_mismatch(state, device_id, local_serial);
    }
    if source == SOURCE_SUPABASE_BRIDGE_INIT {
        return false;
    }
    source == SOURCE_SUPABASE_BRIDGE
        && !is_reset_confirmation_state(state)
        && !is_game_state_payload(state)
        && !device_identity_mismatch(state, device_id, local_serial)
}

fn handle_realtime_record(
    record: &Value,
    writer: &OutSender,
    realtime_connected: &Arc<AtomicBool>,
    cfg: &SupabaseConfig,
    emit_health: &dyn Fn(&str),
) {
    let state = match record.get("state") {
        Some(v) => v.clone(),
        None => return,
    };
    let source = record
        .get("last_update_source")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    if should_filter_bridge_echo(source, &state, &cfg.device_id, cfg.local_serial.as_deref()) {
        return;
    }
    let config_payload = build_config_payload(record, &state);
    if send_msg(writer, "remote_row", config_payload).is_ok() {
        realtime_connected.store(true, Ordering::Relaxed);
        emit_health("connected");
    }
}

fn resolve_realtime_addresses(host: &str, port: u16) -> Result<Vec<SocketAddr>> {
    if REALTIME_DNS_RESOLUTION_IN_FLIGHT.swap(true, Ordering::AcqRel) {
        return Err(anyhow::anyhow!(
            "realtime host resolution already in progress"
        ));
    }
    let host = host.to_string();
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let result = (host.as_str(), port)
            .to_socket_addrs()
            .map(|addresses| addresses.collect::<Vec<_>>());
        let _ = tx.send(result);
        REALTIME_DNS_RESOLUTION_IN_FLIGHT.store(false, Ordering::Release);
    });

    match rx.recv_timeout(Duration::from_secs(REALTIME_CONNECT_TIMEOUT_SECS)) {
        Ok(Ok(addresses)) if !addresses.is_empty() => Ok(addresses),
        Ok(Ok(_)) => Err(anyhow::anyhow!("realtime host resolved to no addresses")),
        Ok(Err(error)) => Err(anyhow::anyhow!("failed to resolve realtime host: {error}")),
        Err(mpsc::RecvTimeoutError::Timeout) => Err(anyhow::anyhow!(
            "realtime host resolution timed out after {REALTIME_CONNECT_TIMEOUT_SECS}s"
        )),
        Err(mpsc::RecvTimeoutError::Disconnected) => Err(anyhow::anyhow!(
            "realtime host resolver stopped unexpectedly"
        )),
    }
}

fn connect_realtime(url: &str) -> Result<tungstenite::WebSocket<MaybeTlsStream<TcpStream>>> {
    let parsed = Url::parse(url).context("invalid realtime websocket url")?;
    let host = parsed
        .host_str()
        .context("realtime websocket url has no host")?;
    let port = parsed
        .port_or_known_default()
        .context("realtime websocket url has no port")?;
    let addresses = resolve_realtime_addresses(host, port)?;
    let deadline = Instant::now() + Duration::from_secs(REALTIME_CONNECT_TIMEOUT_SECS);
    let mut stream = None;
    let mut last_error = None;

    for address in addresses {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            break;
        }
        match TcpStream::connect_timeout(&address, remaining) {
            Ok(candidate) => {
                stream = Some(candidate);
                break;
            }
            Err(error) => last_error = Some(error),
        }
    }

    let stream = stream.ok_or_else(|| {
        anyhow::anyhow!(
            "failed to connect to realtime host {host}:{port}: {}",
            last_error
                .map(|error| error.to_string())
                .unwrap_or_else(|| "connection timeout".to_string())
        )
    })?;
    stream
        .set_read_timeout(Some(Duration::from_secs(REALTIME_CONNECT_TIMEOUT_SECS)))
        .context("failed to set realtime connect read timeout")?;
    stream
        .set_write_timeout(Some(Duration::from_secs(REALTIME_CONNECT_TIMEOUT_SECS)))
        .context("failed to set realtime connect write timeout")?;
    let (socket, _) = client_tls(url, stream)
        .map_err(|error| anyhow::anyhow!("realtime websocket handshake failed: {error:?}"))?;
    Ok(socket)
}

fn run_realtime_loop(
    writer: OutSender,
    cfg: SupabaseConfig,
    probe_wake_tx: mpsc::Sender<()>,
    realtime_connected: Arc<AtomicBool>,
    probe_state: Arc<Mutex<ProbeState>>,
) {
    let emit_health = |state: &str| {
        let snap = probe_state
            .lock()
            .expect("probe state lock poisoned")
            .snapshot
            .clone();
        send_bridge_health(&writer, state, &snap);
    };
    let signal_probe = || {
        let _ = probe_wake_tx.send(());
    };
    let ws_url = match build_realtime_ws_url(&cfg) {
        Ok(u) => u,
        Err(e) => {
            eprintln!("bridge: invalid realtime url: {e}");
            realtime_connected.store(false, Ordering::Relaxed);
            emit_health("disconnected");
            signal_probe();
            return;
        }
    };

    let mut backoff_seconds = 1u64;
    loop {
        let mut socket = match connect_realtime(ws_url.as_str()) {
            Ok(socket) => socket,
            Err(e) => {
                eprintln!("bridge: realtime connect failed: {e}");
                realtime_connected.store(false, Ordering::Relaxed);
                emit_health("disconnected");
                signal_probe();
                thread::sleep(Duration::from_secs(backoff_seconds));
                backoff_seconds = (backoff_seconds * 2).min(30);
                continue;
            }
        };
        backoff_seconds = 1;
        set_ws_read_timeout(&mut socket, Some(Duration::from_secs(10)));

        let topic = "realtime:public:dartsnut_bridge";
        let join_payload = json!({
            "topic": topic,
            "event": "phx_join",
            "payload": {
                "config": {
                    "broadcast": {"self": false},
                    "postgres_changes": [
                        {
                            "event": "*",
                            "schema": "public",
                            "table": "remote_devices",
                            "filter": format!("device_id=eq.{}", cfg.device_id),
                        }
                    ]
                },
                "access_token": cfg.key,
            },
            "ref": "1",
        });
        if socket
            .send(Message::Text(join_payload.to_string().into()))
            .is_err()
        {
            realtime_connected.store(false, Ordering::Relaxed);
            emit_health("disconnected");
            signal_probe();
            thread::sleep(Duration::from_secs(backoff_seconds));
            backoff_seconds = (backoff_seconds * 2).min(30);
            continue;
        }

        realtime_connected.store(true, Ordering::Relaxed);
        emit_health("connected");
        signal_probe();
        let mut heartbeat_ref: u64 = 2;
        let mut ticks_since_heartbeat = 0u64;
        // Heartbeats sent since the last inbound message. Any frame from the server
        // (postgres_changes, phx_reply, etc.) proves the connection is alive and
        // resets this. If two consecutive heartbeats go unanswered (~60s of total
        // silence) the socket is half-open: force a reconnect instead of trusting it.
        let mut heartbeats_unanswered = 0u64;

        loop {
            match socket.read() {
                Ok(msg) => {
                    if let Message::Text(text) = msg {
                        // Any inbound text frame is proof of liveness.
                        heartbeats_unanswered = 0;
                        let parsed: Value = match serde_json::from_str(&text) {
                            Ok(v) => v,
                            Err(_) => continue,
                        };
                        let event = parsed.get("event").and_then(|e| e.as_str()).unwrap_or("");
                        if event != "postgres_changes" {
                            continue;
                        }
                        let payload = match parsed.get("payload") {
                            Some(p) => p,
                            None => continue,
                        };
                        let record = match extract_record_from_payload(payload) {
                            Some(r) => r,
                            None => continue,
                        };
                        handle_realtime_record(
                            record,
                            &writer,
                            &realtime_connected,
                            &cfg,
                            &emit_health,
                        );
                    }
                }
                Err(e) => {
                    if let tungstenite::Error::Io(ioe) = &e {
                        if ioe.kind() == ErrorKind::WouldBlock || ioe.kind() == ErrorKind::TimedOut
                        {
                            ticks_since_heartbeat += 1;
                            if ticks_since_heartbeat >= 3 {
                                ticks_since_heartbeat = 0;
                                // A prior heartbeat is still unanswered after a full
                                // interval: the connection is half-open. Drop it.
                                if heartbeats_unanswered >= 2 {
                                    eprintln!(
                                        "bridge: realtime heartbeat unanswered; reconnecting"
                                    );
                                    realtime_connected.store(false, Ordering::Relaxed);
                                    emit_health("disconnected");
                                    signal_probe();
                                    break;
                                }
                                let hb_payload = json!({
                                    "topic": "phoenix",
                                    "event": "heartbeat",
                                    "payload": {},
                                    "ref": heartbeat_ref.to_string(),
                                });
                                heartbeat_ref += 1;
                                if socket
                                    .send(Message::Text(hb_payload.to_string().into()))
                                    .is_err()
                                {
                                    realtime_connected.store(false, Ordering::Relaxed);
                                    emit_health("disconnected");
                                    signal_probe();
                                    break;
                                }
                                heartbeats_unanswered += 1;
                            }
                            continue;
                        }
                    }
                    eprintln!("bridge: realtime read error: {e}");
                    realtime_connected.store(false, Ordering::Relaxed);
                    emit_health("disconnected");
                    signal_probe();
                    break;
                }
            }
        }
        thread::sleep(Duration::from_secs(backoff_seconds));
        backoff_seconds = (backoff_seconds * 2).min(30);
    }
}

fn main() -> Result<()> {
    let args: Vec<String> = env::args().collect();
    if args.iter().any(|a| a == "--probe-latency") {
        let cfg = load_supabase_config()?;
        let client = Client::builder()
            .timeout(Duration::from_secs(3))
            .build()
            .context("failed to build probe http client")?;
        let rpc_apply_lock = Arc::new(Mutex::new(()));
        let probe_state = Arc::new(Mutex::new(ProbeState::default()));
        let snapshot =
            probe_idle_device_updated_at_write(&client, &cfg, &rpc_apply_lock, &probe_state, None);
        if snapshot.probe_ok {
            println!(
                "{}",
                json!({
                    "rest_latency_ms": snapshot.latency_ms,
                    "rest_probe_ok": true
                })
            );
            return Ok(());
        }
        println!("{}", json!({ "rest_probe_ok": false }));
        std::process::exit(1);
    }

    let socket_path = parse_socket_path();
    let cfg = load_supabase_config()?;
    let client = Client::builder()
        .timeout(Duration::from_secs(10))
        .build()
        .context("failed to build http client")?;

    let stream = loop {
        match UnixStream::connect(&socket_path) {
            Ok(s) => break s,
            Err(_) => thread::sleep(Duration::from_millis(250)),
        }
    };
    stream
        .set_read_timeout(Some(Duration::from_secs(1)))
        .context("failed to set read timeout")?;
    // Bound how long a single write to Python may block. Without this a stalled
    // consumer would let `write_all` block forever, freezing whichever thread holds
    // the writer and (previously) wedging the realtime reader so it never reconnected.
    stream
        .set_write_timeout(Some(Duration::from_secs(WRITE_TIMEOUT_SECS)))
        .context("failed to set write timeout")?;
    let write_stream = stream.try_clone()?;
    let reader = BufReader::new(stream);

    // All outbound messages funnel through this bounded channel and are written by a
    // single dedicated thread. Producers (`send_msg`) never block on the socket: if
    // the channel fills (Python not draining) they drop the message and keep going.
    let (out_tx, out_rx) = mpsc::sync_channel::<String>(OUT_CHANNEL_CAPACITY);
    thread::spawn(move || {
        let mut write_stream = write_stream;
        for line in out_rx {
            if write_stream.write_all(line.as_bytes()).is_err() || write_stream.flush().is_err() {
                // Python side is gone or unresponsive past the write timeout. The
                // bridge can't recover this unix socket on its own (Python owns the
                // listener); exit so the supervisor respawns us with a fresh pipe.
                eprintln!("bridge: unix writer failed; exiting for respawn");
                std::process::exit(1);
            }
        }
    });
    let writer = out_tx;

    send_msg(&writer, "ready", json!({}))?;

    let probe_state = Arc::new(Mutex::new(ProbeState::default()));
    let rpc_apply_lock = Arc::new(Mutex::new(()));
    let realtime_connected = Arc::new(AtomicBool::new(false));
    let probe_in_flight = Arc::new(AtomicBool::new(false));
    let current_user_id = Arc::new(Mutex::new(None::<String>));
    let (probe_wake_tx, probe_wake_rx) = mpsc::channel();

    let writer_probe = writer.clone();
    let cfg_probe = cfg.clone();
    let probe_state_probe = Arc::clone(&probe_state);
    let rpc_apply_lock_probe = Arc::clone(&rpc_apply_lock);
    let realtime_connected_probe = Arc::clone(&realtime_connected);
    let probe_in_flight_probe = Arc::clone(&probe_in_flight);
    let current_user_id_probe = Arc::clone(&current_user_id);
    thread::spawn(move || {
        run_rest_probe_loop(
            writer_probe,
            cfg_probe,
            probe_wake_rx,
            realtime_connected_probe,
            probe_state_probe,
            rpc_apply_lock_probe,
            probe_in_flight_probe,
            current_user_id_probe,
        );
    });
    let _ = probe_wake_tx.send(());

    let writer_clone = writer.clone();
    let cfg_clone = cfg.clone();
    let probe_state_rt = Arc::clone(&probe_state);
    let probe_wake_tx_rt = probe_wake_tx.clone();
    let realtime_connected_rt = Arc::clone(&realtime_connected);
    thread::spawn(move || {
        run_realtime_loop(
            writer_clone,
            cfg_clone,
            probe_wake_tx_rt,
            realtime_connected_rt,
            probe_state_rt,
        );
    });

    let rpc_apply_lock_main = Arc::clone(&rpc_apply_lock);
    let probe_state_main = Arc::clone(&probe_state);
    for line in reader.lines() {
        let line = match line {
            Ok(l) => l,
            Err(_) => continue,
        };
        if line.trim().is_empty() {
            continue;
        }
        let msg: BridgeMessage = match serde_json::from_str(&line) {
            Ok(v) => v,
            Err(_) => continue,
        };
        if let Ok(mut current) = current_user_id.lock() {
            *current = msg.user_id.clone();
        }
        let write_ref = msg.r#ref.clone().unwrap_or_else(|| "legacy".to_string());
        let is_full = msg.full.unwrap_or(false);
        match msg.kind.as_str() {
            "initial_state" | "rpc_patch" => {
                let full = is_full || msg.kind == "initial_state";
                let result = if full && msg.kind == "initial_state" {
                    apply_initial_state_with_retry(
                        &client,
                        &cfg,
                        msg.payload,
                        &rpc_apply_lock_main,
                        &probe_state_main,
                        msg.user_id.as_deref(),
                    )
                } else {
                    rpc_apply_patch_recorded(
                        &client,
                        &cfg,
                        msg.payload,
                        full,
                        msg.source.as_deref(),
                        msg.user_id.as_deref(),
                        &rpc_apply_lock_main,
                        &probe_state_main,
                    )
                };
                send_rpc_result(&writer, &write_ref, &result);
            }
            "device_state" => {
                let result = rpc_apply_patch_recorded(
                    &client,
                    &cfg,
                    msg.payload,
                    false,
                    msg.source.as_deref(),
                    msg.user_id.as_deref(),
                    &rpc_apply_lock_main,
                    &probe_state_main,
                );
                send_rpc_result(&writer, &write_ref, &result);
            }
            // Reset is its own kind rather than an optional URL on the patch kinds:
            // it reaches a different function with a one-argument contract, so the
            // payload carries nothing but the device id the bridge already knows.
            // `p_user_id` is deliberately absent: `reset_remote_device` accepts only
            // the device id, and the reset has no presence attribution to record.
            // The cached `current_user_id` still follows the loop-wide rule that any
            // accepted frame overwrites it, so a caller that wants the idle heartbeat
            // to keep writing a user id sends `user_id` on its reset frame exactly as
            // it does on a patch frame.
            "reset_device" => {
                let result = rpc_reset_device_recorded(
                    &client,
                    &cfg,
                    &rpc_apply_lock_main,
                    &probe_state_main,
                );
                send_rpc_result(&writer, &write_ref, &result);
            }
            _ => {}
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Read;

    #[test]
    fn initial_identity_patch_keeps_only_canonical_identity_fields() {
        let patch = initial_identity_patch(&json!({
            "device_info": {
                "id": "AA:BB:CC:DD:EE:FF",
                "sn": "SN-1",
                "name": "Board"
            },
            "volume": 50
        }))
        .expect("identity patch");

        assert_eq!(
            patch,
            json!({
                "device_info": {
                    "id": "AA:BB:CC:DD:EE:FF",
                    "sn": "SN-1"
                }
            })
        );
    }

    #[test]
    fn initial_identity_patch_is_absent_without_identity_fields() {
        assert!(initial_identity_patch(&json!({"volume": 50})).is_none());
    }
    #[test]
    fn reset_confirmation_shape_is_detected() {
        let state = json!({
            "ip_address": "",
            "ssid": "",
            "pages": [],
            "games": [],
            "dim_window": {"dim_window_enabled": false}
        });
        assert!(is_reset_confirmation_state(&state));
    }

    #[test]
    fn reset_confirmation_requires_empty_ip_and_dim_disabled() {
        let non_reset_state = json!({
            "ip_address": "192.168.1.2",
            "dim_window": {"dim_window_enabled": false}
        });
        assert!(!is_reset_confirmation_state(&non_reset_state));

        let non_reset_state2 = json!({
            "ip_address": "",
            "dim_window": {"dim_window_enabled": true}
        });
        assert!(!is_reset_confirmation_state(&non_reset_state2));
    }

    #[test]
    fn game_state_payload_detects_games_array() {
        assert!(is_game_state_payload(&json!({"games": []})));
        assert!(is_game_state_payload(
            &json!({"games": [{"id":"g1","status":"ready"}]})
        ));
        assert!(!is_game_state_payload(&json!({"games": null})));
        assert!(!is_game_state_payload(&json!({"brightness": 70})));
    }

    #[test]
    fn bridge_echo_filter_allows_init_source_reset_roundtrip() {
        let state = json!({
            "ip_address": "",
            "ssid": "",
            "pages": [],
            "games": [],
            "dim_window": {"dim_window_enabled": false}
        });
        assert!(!should_filter_bridge_echo(
            SOURCE_SUPABASE_BRIDGE_INIT,
            &state,
            "AA:BB:CC:DD:EE:FF",
            Some("SN-1")
        ));
    }

    #[test]
    fn matching_identity_heartbeat_is_filtered() {
        let state = json!({
            "device_updated_at": "2026-06-05T08:40:58Z",
            "device_info": {"id": "AA:BB:CC:DD:EE:FF", "sn": "SN-1"},
            "pages": [{"uuid": "p1"}],
            "games": [{"id": "chess", "status": "ready"}]
        });
        assert!(should_filter_bridge_echo(
            SOURCE_SUPABASE_BRIDGE_HEARTBEAT,
            &state,
            "AA:BB:CC:DD:EE:FF",
            Some("SN-1")
        ));
    }

    #[test]
    fn mismatched_identity_heartbeat_is_forwarded() {
        let state = json!({
            "device_info": {"id": "00:00:00:00:00:01", "sn": "STALE"}
        });
        assert!(!should_filter_bridge_echo(
            SOURCE_SUPABASE_BRIDGE_HEARTBEAT,
            &state,
            "AA:BB:CC:DD:EE:FF",
            Some("SN-1")
        ));
    }

    #[test]
    fn remote_serial_check_is_skipped_without_local_serial_source() {
        let state = json!({
            "device_info": {"id": "AA:BB:CC:DD:EE:FF", "sn": "STALE"}
        });
        assert!(should_filter_bridge_echo(
            SOURCE_SUPABASE_BRIDGE_HEARTBEAT,
            &state,
            "AA:BB:CC:DD:EE:FF",
            None
        ));
    }

    #[test]
    fn bridge_echo_filter_still_forwards_bridge_games_echo() {
        let state = json!({
            "games": [{"id": "chess", "status": "ready"}]
        });
        assert!(!should_filter_bridge_echo(
            SOURCE_SUPABASE_BRIDGE,
            &state,
            "AA:BB:CC:DD:EE:FF",
            Some("SN-1")
        ));
    }

    #[test]
    fn matching_identity_bridge_echo_is_filtered() {
        let state = json!({
            "device_info": {"id": "AA:BB:CC:DD:EE:FF", "sn": "SN-1"}
        });
        assert!(should_filter_bridge_echo(
            SOURCE_SUPABASE_BRIDGE,
            &state,
            "AA:BB:CC:DD:EE:FF",
            Some("SN-1")
        ));
    }

    #[test]
    fn mismatched_identity_bridge_echo_is_forwarded() {
        let state = json!({
            "device_info": {"id": "00:00:00:00:00:01", "sn": "STALE"}
        });
        assert!(!should_filter_bridge_echo(
            SOURCE_SUPABASE_BRIDGE,
            &state,
            "AA:BB:CC:DD:EE:FF",
            Some("SN-1")
        ));
    }
    #[test]
    fn build_config_payload_includes_record_metadata() {
        let record = json!({
            "updated_at": "2026-04-01T12:00:01Z",
            "last_update_source": "mobile_app_test"
        });
        let state = json!({
            "games": [{"id": "chess", "status": "ready"}]
        });

        let payload = build_config_payload(&record, &state);
        assert_eq!(
            payload.get("updated_at").and_then(|v| v.as_str()),
            Some("2026-04-01T12:00:01Z")
        );
        assert_eq!(
            payload.get("last_update_source").and_then(|v| v.as_str()),
            Some("mobile_app_test")
        );
        assert!(payload.get("games").is_some());
    }

    #[test]
    fn rpc_patch_url_uses_v3_function() {
        let cfg = SupabaseConfig {
            url: "https://example.supabase.co".to_string(),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: None,
        };

        assert_eq!(
            rpc_patch_url(&cfg),
            "https://example.supabase.co/rest/v1/rpc/apply_remote_device_patch_v3"
        );
    }

    #[test]
    fn bridge_ignores_records_without_device_state() {
        let (config_tx, config_rx) = mpsc::sync_channel::<String>(1);
        let connected = Arc::new(AtomicBool::new(false));
        let record = json!({
            "table": "remote_device_commands",
            "device_id": "AA:BB:CC:DD:EE:FF",
            "command": "ls",
            "updated_at": "2026-07-02T00:00:00Z",
            "last_update_source": "mobile_app"
        });
        let cfg = SupabaseConfig {
            url: "http://127.0.0.1".to_string(),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: None,
        };

        handle_realtime_record(&record, &config_tx, &connected, &cfg, &|_| {});

        assert!(config_rx.try_recv().is_err());
        assert!(!connected.load(Ordering::Relaxed));
    }

    #[test]
    fn rpc_games_patch_posts_to_v3_merge_rpc_as_partial() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        let addr = listener.local_addr().expect("addr");
        let (tx, rx) = mpsc::channel();
        let server = thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 8192];
                let n = stream.read(&mut buf).unwrap_or(0);
                let request = String::from_utf8_lossy(&buf[..n]).to_string();
                tx.send(request).expect("send request");
                let body = b"[]";
                let response = format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                let _ = stream.write_all(response.as_bytes());
                let _ = stream.write_all(body);
            }
        });

        let cfg = SupabaseConfig {
            url: format!("http://127.0.0.1:{}", addr.port()),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: None,
        };
        let client = Client::builder()
            .timeout(Duration::from_secs(3))
            .build()
            .expect("client");

        rpc_apply_patch(
            &client,
            &cfg,
            json!({"games": [{"id": "pico8", "status": "ready", "version": "1"}]}),
            false,
            None,
            None,
        )
        .expect("rpc patch");
        let request = rx.recv_timeout(Duration::from_secs(3)).expect("request");
        let _ = server.join();

        let first_line = request.lines().next().unwrap_or("");
        assert_eq!(
            first_line,
            "POST /rest/v1/rpc/apply_remote_device_patch_v3 HTTP/1.1"
        );
        let body = request.split("\r\n\r\n").nth(1).expect("http body");
        let body: Value = serde_json::from_str(body).expect("json body");
        assert_eq!(body.get("p_full"), Some(&json!(false)));
        assert_eq!(
            body.get("p_patch").and_then(|p| p.get("games")),
            Some(&json!([{"id": "pico8", "status": "ready", "version": "1"}]))
        );
    }

    #[test]
    fn existing_remote_row_gets_identity_reconciliation_patch() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        let addr = listener.local_addr().expect("addr");
        listener
            .set_nonblocking(true)
            .expect("set listener nonblocking");
        let (tx, rx) = mpsc::channel();
        let server = thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(3);
            while Instant::now() < deadline {
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        let mut buf = [0u8; 8192];
                        let n = stream.read(&mut buf).unwrap_or(0);
                        let request = String::from_utf8_lossy(&buf[..n]).to_string();
                        tx.send(request).expect("send request");
                        let body = br#"[{"device_id":"AA:BB:CC:DD:EE:FF"}]"#;
                        let response = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            body.len()
                        );
                        let _ = stream.write_all(response.as_bytes());
                        let _ = stream.write_all(body);
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(10));
                    }
                    Err(_) => break,
                }
            }
        });

        let cfg = SupabaseConfig {
            url: format!("http://127.0.0.1:{}", addr.port()),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: Some("SN-1".to_string()),
        };
        let client = Client::builder()
            .timeout(Duration::from_secs(3))
            .build()
            .expect("client");
        let rpc_lock = Arc::new(Mutex::new(()));
        let probe_state = Arc::new(Mutex::new(ProbeState::default()));

        apply_initial_state_with_retry(
            &client,
            &cfg,
            json!({
                "device_info": {
                    "id": "AA:BB:CC:DD:EE:FF",
                    "sn": "SN-1",
                    "name": "Board"
                }
            }),
            &rpc_lock,
            &probe_state,
            None,
        )
        .expect("identity patch for existing row");

        let lookup = rx.recv_timeout(Duration::from_secs(3)).expect("lookup");
        let patch = rx.recv_timeout(Duration::from_secs(3)).expect("patch");
        let _ = server.join();
        assert!(lookup.starts_with("GET /rest/v1/remote_devices?"));
        assert!(patch.starts_with("POST /rest/v1/rpc/apply_remote_device_patch_v3 "));
        let body = patch.split("\r\n\r\n").nth(1).expect("http body");
        let body: Value = serde_json::from_str(body).expect("json body");
        assert_eq!(body.get("p_full"), Some(&json!(false)));
        assert_eq!(
            body.get("p_patch"),
            Some(&json!({"device_info": {"id": "AA:BB:CC:DD:EE:FF", "sn": "SN-1"}}))
        );
        assert_eq!(
            body.get("p_source"),
            Some(&json!(SOURCE_SUPABASE_BRIDGE_INIT))
        );
    }

    #[test]
    fn existing_row_identity_patch_retries_after_transient_failure() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        let addr = listener.local_addr().expect("addr");
        listener
            .set_nonblocking(true)
            .expect("set listener nonblocking");
        let (tx, rx) = mpsc::channel();
        let server = thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(5);
            let mut index = 0;
            while index < 4 && Instant::now() < deadline {
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        let mut buf = [0u8; 8192];
                        let n = stream.read(&mut buf).unwrap_or(0);
                        let request = String::from_utf8_lossy(&buf[..n]).to_string();
                        tx.send(request).expect("send request");
                        let (status, status_text, body): (u16, &str, &[u8]) = if index == 1 {
                            (500, "Internal Server Error", b"temporary")
                        } else if index == 0 || index == 2 {
                            (200, "OK", br#"[{"device_id":"AA:BB:CC:DD:EE:FF"}]"#)
                        } else {
                            (200, "OK", b"{}")
                        };
                        let response = format!(
                            "HTTP/1.1 {status} {status_text}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            body.len()
                        );
                        let _ = stream.write_all(response.as_bytes());
                        let _ = stream.write_all(body);
                        index += 1;
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(10));
                    }
                    Err(_) => break,
                }
            }
        });

        let cfg = SupabaseConfig {
            url: format!("http://127.0.0.1:{}", addr.port()),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: Some("SN-1".to_string()),
        };
        let client = Client::builder()
            .timeout(Duration::from_secs(3))
            .build()
            .expect("client");
        let rpc_lock = Arc::new(Mutex::new(()));
        let probe_state = Arc::new(Mutex::new(ProbeState::default()));

        apply_initial_state_with_retry(
            &client,
            &cfg,
            json!({"device_info": {"id": "AA:BB:CC:DD:EE:FF", "sn": "SN-1"}}),
            &rpc_lock,
            &probe_state,
            None,
        )
        .expect("identity patch retry");

        let requests: Vec<String> = (0..4)
            .map(|_| rx.recv_timeout(Duration::from_secs(5)).expect("request"))
            .collect();
        let _ = server.join();
        assert!(requests[0].starts_with("GET /rest/v1/remote_devices?"));
        assert!(requests[1].starts_with("POST /rest/v1/rpc/apply_remote_device_patch_v3 "));
        assert!(requests[2].starts_with("GET /rest/v1/remote_devices?"));
        assert!(requests[3].starts_with("POST /rest/v1/rpc/apply_remote_device_patch_v3 "));
    }

    #[test]
    fn failed_existence_probe_never_writes_full_local_state() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        let addr = listener.local_addr().expect("addr");
        listener
            .set_nonblocking(true)
            .expect("set listener nonblocking");
        let (tx, rx) = mpsc::channel();
        // Fixed request count: failing probe, retried probe, full write. The
        // server exits by itself, so the channel is drained after `join` and no
        // request can be lost to a race.
        let expected_requests = 3;
        let server = thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(10);
            let mut index = 0;
            while index < expected_requests && Instant::now() < deadline {
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        let mut buf = [0u8; 8192];
                        let n = stream.read(&mut buf).unwrap_or(0);
                        if n == 0 {
                            // Connection closed by the client (pooled keep-alive),
                            // not a request: it must not consume a server slot.
                            continue;
                        }
                        let request = String::from_utf8_lossy(&buf[..n]).to_string();
                        let _ = tx.send(request);
                        let (status, status_text, body): (u16, &str, &[u8]) = match index {
                            0 => (500, "Internal Server Error", b"temporary"),
                            1 => (200, "OK", b"[]"),
                            _ => (200, "OK", b"{}"),
                        };
                        let response = format!(
                            "HTTP/1.1 {status} {status_text}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            body.len()
                        );
                        let _ = stream.write_all(response.as_bytes());
                        let _ = stream.write_all(body);
                        index += 1;
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(10));
                    }
                    Err(_) => break,
                }
            }
        });

        let cfg = SupabaseConfig {
            url: format!("http://127.0.0.1:{}", addr.port()),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: Some("SN-1".to_string()),
        };
        let client = Client::builder()
            .timeout(Duration::from_secs(3))
            .build()
            .expect("client");
        let rpc_lock = Arc::new(Mutex::new(()));
        let probe_state = Arc::new(Mutex::new(ProbeState::default()));

        apply_initial_state_with_retry(
            &client,
            &cfg,
            json!({
                "device_info": {"id": "AA:BB:CC:DD:EE:FF", "sn": "SN-1"},
                "volume": 50
            }),
            &rpc_lock,
            &probe_state,
            None,
        )
        .expect("absent row creation after probe retry");

        let _ = server.join();
        let requests: Vec<String> = rx.try_iter().collect();

        assert!(requests[0].starts_with("GET /rest/v1/remote_devices?"));

        let first_post = requests
            .iter()
            .position(|r| r.starts_with("POST /rest/v1/rpc/apply_remote_device_patch_v3 "));
        let replies_before_write = &requests[1..first_post.unwrap_or(requests.len())];
        assert!(
            !replies_before_write.is_empty(),
            "the failed probe must be retried before any write: {requests:?}"
        );
        assert!(
            replies_before_write
                .iter()
                .all(|r| r.starts_with("GET /rest/v1/remote_devices?")),
            "no write may follow an inconclusive probe: {requests:?}"
        );
        let first_post = first_post.expect("the confirmed-absent row must still be created");

        let body = requests[first_post]
            .split("\r\n\r\n")
            .nth(1)
            .expect("http body");
        let body: Value = serde_json::from_str(body).expect("json body");
        assert_eq!(
            body.get("p_full"),
            Some(&json!(true)),
            "once the row is confirmed absent, creation still writes full local state"
        );
    }

    #[test]
    fn failed_existence_probe_does_not_patch_a_present_row() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        let addr = listener.local_addr().expect("addr");
        listener
            .set_nonblocking(true)
            .expect("set listener nonblocking");
        let (tx, rx) = mpsc::channel();
        // Fixed request count: failing probe, retried probe, identity patch.
        let expected_requests = 3;
        let server = thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(10);
            let mut index = 0;
            while index < expected_requests && Instant::now() < deadline {
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        let mut buf = [0u8; 8192];
                        let n = stream.read(&mut buf).unwrap_or(0);
                        if n == 0 {
                            // Connection closed by the client (pooled keep-alive),
                            // not a request: it must not consume a server slot.
                            continue;
                        }
                        let request = String::from_utf8_lossy(&buf[..n]).to_string();
                        let _ = tx.send(request);
                        let (status, status_text, body): (u16, &str, &[u8]) = match index {
                            0 => (503, "Service Unavailable", b"temporary"),
                            1 => (200, "OK", br#"[{"device_id":"AA:BB:CC:DD:EE:FF"}]"#),
                            _ => (200, "OK", b"{}"),
                        };
                        let response = format!(
                            "HTTP/1.1 {status} {status_text}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            body.len()
                        );
                        let _ = stream.write_all(response.as_bytes());
                        let _ = stream.write_all(body);
                        index += 1;
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(10));
                    }
                    Err(_) => break,
                }
            }
        });

        let cfg = SupabaseConfig {
            url: format!("http://127.0.0.1:{}", addr.port()),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: Some("SN-1".to_string()),
        };
        let client = Client::builder()
            .timeout(Duration::from_secs(3))
            .build()
            .expect("client");
        let rpc_lock = Arc::new(Mutex::new(()));
        let probe_state = Arc::new(Mutex::new(ProbeState::default()));

        apply_initial_state_with_retry(
            &client,
            &cfg,
            json!({
                "device_info": {"id": "AA:BB:CC:DD:EE:FF", "sn": "SN-1"},
                "pages": [{"id": "p1"}],
                "volume": 50
            }),
            &rpc_lock,
            &probe_state,
            None,
        )
        .expect("identity patch after probe retry");

        let _ = server.join();
        let requests: Vec<String> = rx.try_iter().collect();

        assert!(requests[0].starts_with("GET /rest/v1/remote_devices?"));
        assert!(
            requests[1].starts_with("GET /rest/v1/remote_devices?"),
            "the failed probe must be retried before any write: {requests:?}"
        );
        assert!(
            requests[2].starts_with("POST /rest/v1/rpc/apply_remote_device_patch_v3 "),
            "the retried probe is definitive and must be acted on: {requests:?}"
        );
        assert_eq!(
            requests.len(),
            3,
            "no further write may be issued: {requests:?}"
        );

        let body = requests[2].split("\r\n\r\n").nth(1).expect("http body");
        let body: Value = serde_json::from_str(body).expect("json body");
        assert_eq!(body.get("p_full"), Some(&json!(false)));
        assert_eq!(
            body.get("p_patch"),
            Some(&json!({"device_info": {"id": "AA:BB:CC:DD:EE:FF", "sn": "SN-1"}}))
        );
    }

    #[test]
    fn outbound_within_idle_window_true_after_recent_outbound() {
        let mut state = ProbeState::default();
        record_outbound_success(&mut state, 42);
        assert!(outbound_within_idle_window(
            &state,
            Duration::from_secs(PROBE_INTERVAL_SECS)
        ));
    }

    #[test]
    fn outbound_within_idle_window_false_when_never_outbound() {
        let state = ProbeState::default();
        assert!(!outbound_within_idle_window(
            &state,
            Duration::from_secs(PROBE_INTERVAL_SECS)
        ));
    }

    #[test]
    fn record_outbound_failure_clears_probe_ok_but_keeps_last_outbound_at() {
        let mut state = ProbeState::default();
        record_outbound_success(&mut state, 10);
        let at = state.last_outbound_at;
        record_outbound_failure(&mut state);
        assert!(!state.snapshot.probe_ok);
        assert!(state.snapshot.latency_ms.is_none());
        assert_eq!(state.last_outbound_at, at);
    }

    #[test]
    fn run_probe_tick_reuses_snapshot_when_outbound_recent() {
        let cfg = SupabaseConfig {
            url: "http://127.0.0.1:1".to_string(),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: None,
        };
        let client = Client::builder()
            .timeout(Duration::from_millis(50))
            .build()
            .expect("client");
        let probe_state = Arc::new(Mutex::new(ProbeState::default()));
        {
            let mut s = probe_state.lock().expect("lock");
            record_outbound_success(&mut s, 99);
        }
        let rpc_lock = Arc::new(Mutex::new(()));
        let snap = run_probe_tick(&client, &cfg, &rpc_lock, &probe_state, None);
        assert!(snap.probe_ok);
        assert_eq!(snap.latency_ms, Some(99));
    }

    #[test]
    fn successful_game_patch_suppresses_extra_idle_heartbeat() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        let addr = listener.local_addr().expect("addr");
        let server = thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 4096];
                let _ = stream.read(&mut buf);
                let body = b"[]";
                let response = format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                let _ = stream.write_all(response.as_bytes());
                let _ = stream.write_all(body);
            }
        });

        let cfg = SupabaseConfig {
            url: format!("http://127.0.0.1:{}", addr.port()),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: None,
        };
        let client = Client::builder()
            .timeout(Duration::from_secs(3))
            .build()
            .expect("client");
        let rpc_lock = Arc::new(Mutex::new(()));
        let probe_state = Arc::new(Mutex::new(ProbeState::default()));

        rpc_apply_patch_recorded(
            &client,
            &cfg,
            json!({"games": [{"id": "pico8", "status": "playing"}]}),
            false,
            None,
            None,
            &rpc_lock,
            &probe_state,
        )
        .expect("game patch");
        let _ = server.join();

        let snap = run_probe_tick(&client, &cfg, &rpc_lock, &probe_state, None);
        assert!(snap.probe_ok);
        assert!(snap.latency_ms.is_some());
    }

    #[test]
    fn probe_idle_device_updated_at_write_records_latency_on_rpc_success() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        let addr = listener.local_addr().expect("addr");
        let (tx, rx) = mpsc::channel();
        let server = thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 4096];
                let n = stream.read(&mut buf).unwrap_or(0);
                let request = String::from_utf8_lossy(&buf[..n]).to_string();
                tx.send(request).expect("send request");
                let body = b"[]";
                let response = format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                let _ = stream.write_all(response.as_bytes());
                let _ = stream.write_all(body);
            }
        });

        let cfg = SupabaseConfig {
            url: format!("http://127.0.0.1:{}", addr.port()),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: None,
        };
        let client = Client::builder()
            .timeout(Duration::from_secs(3))
            .build()
            .expect("client");
        let rpc_lock = Arc::new(Mutex::new(()));
        let probe_state = Arc::new(Mutex::new(ProbeState::default()));
        {
            let mut s = probe_state.lock().expect("lock");
            record_outbound_success(&mut s, 77);
        }
        let snapshot =
            probe_idle_device_updated_at_write(&client, &cfg, &rpc_lock, &probe_state, None);
        let request = rx.recv_timeout(Duration::from_secs(3)).expect("request");
        let _ = server.join();

        assert!(snapshot.probe_ok);
        assert!(snapshot.latency_ms.is_some());
        let body = request.split("\r\n\r\n").nth(1).expect("http body");
        let body: Value = serde_json::from_str(body).expect("json body");
        let patch = body.get("p_patch").expect("p_patch");
        assert_eq!(patch.get("latency"), Some(&json!(77)));
        assert!(patch.get("device_updated_at").is_some());
        let at = probe_state
            .lock()
            .expect("lock")
            .last_outbound_at
            .expect("outbound time");
        assert!(outbound_within_idle_window(
            &ProbeState {
                snapshot: snapshot.clone(),
                last_outbound_at: Some(at),
            },
            Duration::from_secs(PROBE_INTERVAL_SECS)
        ));
    }

    #[test]
    fn probe_idle_device_updated_at_write_fails_on_unreachable_host() {
        let cfg = SupabaseConfig {
            url: "http://127.0.0.1:1".to_string(),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: None,
        };
        let client = Client::builder()
            .timeout(Duration::from_millis(200))
            .build()
            .expect("client");
        let rpc_lock = Arc::new(Mutex::new(()));
        let probe_state = Arc::new(Mutex::new(ProbeState::default()));
        let snapshot =
            probe_idle_device_updated_at_write(&client, &cfg, &rpc_lock, &probe_state, None);
        assert!(!snapshot.probe_ok);
        assert!(snapshot.latency_ms.is_none());
    }

    #[test]
    fn rpc_reset_url_uses_reset_function() {
        let cfg = SupabaseConfig {
            url: "https://example.supabase.co/".to_string(),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: None,
        };

        assert_eq!(
            rpc_reset_url(&cfg),
            "https://example.supabase.co/rest/v1/rpc/reset_remote_device",
            "the reset must reach its own function, not the patch RPC"
        );
    }

    /// The reset kind posts to the reset endpoint with the device's own id as the
    /// sole function argument. A pooled keep-alive close can deliver a zero-byte
    /// read, which is not a request and must not consume the single server slot.
    #[test]
    fn reset_device_kind_posts_device_id_to_reset_rpc() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        let addr = listener.local_addr().expect("addr");
        listener
            .set_nonblocking(true)
            .expect("set listener nonblocking");
        let (tx, rx) = mpsc::channel();
        let server = thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(5);
            while Instant::now() < deadline {
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        let mut buf = [0u8; 8192];
                        let n = stream.read(&mut buf).unwrap_or(0);
                        if n == 0 {
                            // Connection closed by the client (pooled keep-alive),
                            // not a request: it must not consume a server slot.
                            continue;
                        }
                        let request = String::from_utf8_lossy(&buf[..n]).to_string();
                        let _ = tx.send(request);
                        let body = b"[]";
                        let response = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            body.len()
                        );
                        let _ = stream.write_all(response.as_bytes());
                        let _ = stream.write_all(body);
                        break;
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(10));
                    }
                    Err(_) => break,
                }
            }
        });

        let cfg = SupabaseConfig {
            url: format!("http://127.0.0.1:{}", addr.port()),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: None,
        };
        let client = Client::builder()
            .timeout(Duration::from_secs(3))
            .build()
            .expect("client");
        let rpc_lock = Arc::new(Mutex::new(()));
        let probe_state = Arc::new(Mutex::new(ProbeState::default()));
        let (writer, frames) = mpsc::sync_channel::<String>(8);

        let result = rpc_reset_device_recorded(&client, &cfg, &rpc_lock, &probe_state);
        send_rpc_result(&writer, "reset-ref-1", &result);

        let request = rx.recv_timeout(Duration::from_secs(5)).expect("request");
        let _ = server.join();

        assert!(
            result.is_ok(),
            "a 200 from the reset endpoint must be a success: {result:?}"
        );

        let first_line = request.lines().next().unwrap_or("");
        assert_eq!(first_line, "POST /rest/v1/rpc/reset_remote_device HTTP/1.1");
        let body = request.split("\r\n\r\n").nth(1).expect("http body");
        let body: Value = serde_json::from_str(body).expect("json body");
        assert_eq!(
            body.get("p_device_id"),
            Some(&json!("AA:BB:CC:DD:EE:FF")),
            "the reset carries this device's own id"
        );
        assert_eq!(
            body.as_object().map(|o| o.len()),
            Some(1),
            "p_device_id is the function's only argument: {body}"
        );
        assert!(body.get("p_patch").is_none());
        assert!(body.get("p_full").is_none());
        assert!(body.get("p_source").is_none());
        assert!(body.get("p_user_id").is_none());

        let frame: Value =
            serde_json::from_str(&frames.recv_timeout(Duration::from_secs(3)).expect("frame"))
                .expect("frame json");
        assert_eq!(frame.get("kind"), Some(&json!("ack")));
        assert_eq!(
            frame.get("payload").and_then(|p| p.get("ref")),
            Some(&json!("reset-ref-1")),
            "the ack must echo the caller's ref so the outbox can observe it"
        );
    }

    #[test]
    fn reset_device_kind_reports_error_with_same_ref() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        let addr = listener.local_addr().expect("addr");
        let server = thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0u8; 8192];
                let _ = stream.read(&mut buf);
                let body = b"reset failed";
                let response = format!(
                    "HTTP/1.1 500 Internal Server Error\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                let _ = stream.write_all(response.as_bytes());
                let _ = stream.write_all(body);
            }
        });

        let cfg = SupabaseConfig {
            url: format!("http://127.0.0.1:{}", addr.port()),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: None,
        };
        let client = Client::builder()
            .timeout(Duration::from_secs(3))
            .build()
            .expect("client");
        let rpc_lock = Arc::new(Mutex::new(()));
        let probe_state = Arc::new(Mutex::new(ProbeState::default()));
        let (writer, frames) = mpsc::sync_channel::<String>(8);

        let result = rpc_reset_device_recorded(&client, &cfg, &rpc_lock, &probe_state);
        send_rpc_result(&writer, "reset-ref-2", &result);
        let _ = server.join();

        assert!(
            result.is_err(),
            "a 500 from the reset endpoint is a failure"
        );
        assert!(
            !probe_state.lock().expect("probe state").snapshot.probe_ok,
            "a failed reset must clear rest_probe_ok"
        );

        let frame: Value =
            serde_json::from_str(&frames.recv_timeout(Duration::from_secs(3)).expect("frame"))
                .expect("frame json");
        assert_eq!(
            frame.get("kind"),
            Some(&json!("error")),
            "a failed reset is reported as an error, never an ack"
        );
        assert_eq!(
            frame.get("payload").and_then(|p| p.get("ref")),
            Some(&json!("reset-ref-2"))
        );
        assert!(frame
            .get("payload")
            .and_then(|p| p.get("message"))
            .and_then(|m| m.as_str())
            .is_some_and(|m| !m.is_empty()));
    }

    /// The reset shares the patch RPC mutex, so it cannot interleave with a
    /// concurrent ordinary patch. Held here from the test thread, the reset must
    /// not reach the wire; released, the same call must complete.
    #[test]
    fn reset_device_kind_waits_for_the_shared_rpc_lock() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        let addr = listener.local_addr().expect("addr");
        listener
            .set_nonblocking(true)
            .expect("set listener nonblocking");
        let (tx, rx) = mpsc::channel();
        let server = thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(5);
            while Instant::now() < deadline {
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        let mut buf = [0u8; 8192];
                        let n = stream.read(&mut buf).unwrap_or(0);
                        if n == 0 {
                            // Connection closed by the client (pooled keep-alive),
                            // not a request: it must not consume a server slot.
                            continue;
                        }
                        let _ = tx.send(String::from_utf8_lossy(&buf[..n]).to_string());
                        let body = b"[]";
                        let response = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                            body.len()
                        );
                        let _ = stream.write_all(response.as_bytes());
                        let _ = stream.write_all(body);
                        break;
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(10));
                    }
                    Err(_) => break,
                }
            }
        });

        let cfg = SupabaseConfig {
            url: format!("http://127.0.0.1:{}", addr.port()),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            local_serial: None,
        };
        let client = Client::builder()
            .timeout(Duration::from_secs(3))
            .build()
            .expect("client");
        let rpc_lock = Arc::new(Mutex::new(()));
        let probe_state = Arc::new(Mutex::new(ProbeState::default()));

        let guard = rpc_lock.lock().expect("hold the shared rpc lock");
        let reset = {
            let client = client.clone();
            let cfg = cfg.clone();
            let rpc_lock = Arc::clone(&rpc_lock);
            let probe_state = Arc::clone(&probe_state);
            thread::spawn(move || rpc_reset_device_recorded(&client, &cfg, &rpc_lock, &probe_state))
        };

        assert!(
            rx.recv_timeout(Duration::from_millis(300)).is_err(),
            "the reset must not reach the wire while the shared rpc lock is held"
        );

        drop(guard);
        let request = rx
            .recv_timeout(Duration::from_secs(5))
            .expect("the reset proceeds once the lock is released");
        assert!(request.starts_with("POST /rest/v1/rpc/reset_remote_device "));
        assert!(reset.join().expect("reset thread").is_ok());
        let _ = server.join();
    }
}
