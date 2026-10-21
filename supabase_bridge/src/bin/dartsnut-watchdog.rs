use anyhow::{Context, Result};
use chrono::{DateTime, Utc};
use flate2::write::GzEncoder;
use flate2::Compression;
use reqwest::blocking::{multipart, Client};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::env;
use std::fs::{self, File};
use std::io::{ErrorKind, Read, Write};
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};
use tar::Builder;
use tungstenite::stream::MaybeTlsStream;
use tungstenite::{client_tls, Message};
use url::Url;

const EMBEDDED_SUPABASE_URL: Option<&str> = option_env!("DARTSNUT_EMBEDDED_SUPABASE_URL");
const EMBEDDED_SUPABASE_KEY: Option<&str> = option_env!("DARTSNUT_EMBEDDED_SUPABASE_KEY");
const DEFAULT_UPLOAD_URL: &str = "https://api.dartsnut.com/v1/mobile/device-log/upload";
const DEFAULT_LOG_DIR: &str = "logs/supabase_watchdog";
const STOPPED_STATUS_CODE: i32 = 130;
const REALTIME_CONNECT_TIMEOUT_SECS: u64 = 10;
static REALTIME_DNS_RESOLUTION_IN_FLIGHT: AtomicBool = AtomicBool::new(false);

#[derive(Clone, Debug)]
struct SupabaseConfig {
    url: String,
    key: String,
    device_id: String,
}

#[derive(Clone, Debug)]
struct WorkerConfig {
    supabase: SupabaseConfig,
    upload_url: String,
    log_dir: PathBuf,
    repo_root: PathBuf,
}

#[derive(Clone, Debug)]
struct WatchdogTask {
    command_id: String,
    device_id: String,
    command: String,
    command_token: String,
}

#[derive(Debug, Serialize)]
struct WatchdogResult {
    command: String,
    status_code: i32,
    stdout: String,
    stderr: String,
    stopped: bool,
    started_at: String,
    finished_at: String,
}

#[derive(Clone, Debug)]
enum WorkerMessage {
    Record(Value),
}

#[derive(Debug)]
enum TaskInterrupt {
    Stop,
}

#[derive(Debug)]
struct RunningTask {
    task: WatchdogTask,
    started_at: String,
    stop_tx: mpsc::Sender<TaskInterrupt>,
    result_rx: mpsc::Receiver<WatchdogResult>,
}

#[derive(Debug)]
struct LogArchive {
    path: PathBuf,
    log_name: String,
}

#[derive(Debug, Deserialize)]
struct UploadResponse {
    data: Option<UploadData>,
}

#[derive(Debug, Deserialize)]
struct UploadData {
    file_url: Option<String>,
}

fn utc_now_iso() -> String {
    Utc::now().to_rfc3339()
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
                eprintln!("watchdog: failed to resolve BLE device_id: {e}");
                "UNKNOWN-DEVICE".to_string()
            })
        });
    Ok(SupabaseConfig {
        url,
        key,
        device_id,
    })
}

fn load_worker_config() -> Result<WorkerConfig> {
    let repo_root = env::current_dir().context("failed to resolve current directory")?;
    Ok(WorkerConfig {
        supabase: load_supabase_config()?,
        upload_url: env::var("DARTSNUT_LOG_UPLOAD_URL")
            .ok()
            .filter(|v| !v.trim().is_empty())
            .unwrap_or_else(|| DEFAULT_UPLOAD_URL.to_string()),
        log_dir: env::var("DARTSNUT_WATCHDOG_LOG_DIR")
            .map(PathBuf::from)
            .unwrap_or_else(|_| PathBuf::from(DEFAULT_LOG_DIR)),
        repo_root,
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

fn watchdog_source(device_id: &str) -> String {
    format!("dartsnut_watchdog:{device_id}")
}

fn should_filter_watchdog_echo(source: &str, device_id: &str) -> bool {
    source == watchdog_source(device_id)
}

fn watchdog_row_url(cfg: &SupabaseConfig) -> Result<Url> {
    let mut url = Url::parse(&format!(
        "{}/rest/v1/remote_device_commands",
        cfg.url.trim_end_matches('/')
    ))
    .context("invalid remote_device_commands url")?;
    url.query_pairs_mut()
        .append_pair("device_id", &format!("eq.{}", cfg.device_id));
    Ok(url)
}
fn watchdog_running_row_url(cfg: &SupabaseConfig, command_token: &str) -> Result<Url> {
    let mut url = watchdog_row_url(cfg)?;
    url.query_pairs_mut()
        .append_pair("running_command_token", &format!("eq.{command_token}"));
    Ok(url)
}
fn watchdog_completion_row_url(cfg: &SupabaseConfig, command_token: &str) -> Result<Url> {
    let mut url = watchdog_running_row_url(cfg, command_token)?;
    url.query_pairs_mut()
        .append_pair("command_token", &format!("eq.{command_token}"));
    Ok(url)
}

fn watchdog_claim_patch(device_id: &str, command_token: &str, started_at: &str) -> Value {
    json!({
        "command_token": command_token,
        "running_command_token": command_token,
        "started_at": started_at,
        "stop_requested_at": Value::Null,
        "last_update_source": watchdog_source(device_id),
    })
}

fn watchdog_completion_patch(
    device_id: &str,
    _command_token: &str,
    status_code: i32,
    log_filename: &str,
) -> Value {
    json!({
        "command": "",
        "running_command_token": "",
        "started_at": Value::Null,
        "stop_requested_at": Value::Null,
        "status_code": status_code,
        "log_filename": log_filename,
        "last_update_source": watchdog_source(device_id),
    })
}
fn watchdog_abandoned_claim_patch(
    device_id: &str,
    status_code: i32,
    log_filename: &str,
    clear_command: bool,
) -> Value {
    let mut patch = json!({
        "running_command_token": "",
        "started_at": Value::Null,
        "stop_requested_at": Value::Null,
        "status_code": status_code,
        "log_filename": log_filename,
        "last_update_source": watchdog_source(device_id),
    });
    if clear_command {
        patch["command"] = Value::String(String::new());
    }
    patch
}

fn update_watchdog_claim(
    client: &Client,
    cfg: &SupabaseConfig,
    task: &WatchdogTask,
    started_at: &str,
) -> Result<()> {
    client
        .patch(watchdog_row_url(cfg)?)
        .header("apikey", &cfg.key)
        .header("Authorization", format!("Bearer {}", cfg.key))
        .header("Content-Type", "application/json")
        .header("Prefer", "return=minimal")
        .json(&watchdog_claim_patch(
            &cfg.device_id,
            &task.command_token,
            started_at,
        ))
        .send()?
        .error_for_status()?;
    Ok(())
}

fn update_watchdog_completion_guarded(
    client: &Client,
    cfg: &SupabaseConfig,
    task: &WatchdogTask,
    status_code: i32,
    log_filename: &str,
) -> Result<()> {
    let Some(record) = fetch_current_watchdog_record(client, cfg)? else {
        return Ok(());
    };
    let running_token = record
        .get("running_command_token")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    let current_command_token = record
        .get("command_token")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    let current_command = record
        .get("command")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    if running_token != task.command_token
        || current_command_token != task.command_token
        || current_command != task.command
    {
        return Ok(());
    }
    client
        .patch(watchdog_completion_row_url(cfg, &task.command_token)?)
        .header("apikey", &cfg.key)
        .header("Authorization", format!("Bearer {}", cfg.key))
        .header("Content-Type", "application/json")
        .header("Prefer", "return=minimal")
        .json(&watchdog_completion_patch(
            &cfg.device_id,
            &task.command_token,
            status_code,
            log_filename,
        ))
        .send()?
        .error_for_status()?;
    Ok(())
}
fn update_watchdog_abandoned_claim(
    client: &Client,
    cfg: &SupabaseConfig,
    task: &WatchdogTask,
    status_code: i32,
    log_filename: &str,
    clear_command: bool,
) -> Result<()> {
    let Some(record) = fetch_current_watchdog_record(client, cfg)? else {
        return Ok(());
    };
    let running_token = record_text(&record, "running_command_token");
    if running_token != task.command_token {
        return Ok(());
    }
    let patch_url = if clear_command {
        watchdog_completion_row_url(cfg, &task.command_token)?
    } else {
        watchdog_running_row_url(cfg, &task.command_token)?
    };
    client
        .patch(patch_url)
        .header("apikey", &cfg.key)
        .header("Authorization", format!("Bearer {}", cfg.key))
        .header("Content-Type", "application/json")
        .header("Prefer", "return=minimal")
        .json(&watchdog_abandoned_claim_patch(
            &cfg.device_id,
            status_code,
            log_filename,
            clear_command,
        ))
        .send()?
        .error_for_status()?;
    Ok(())
}

fn build_realtime_ws_url(cfg: &SupabaseConfig) -> Result<Url> {
    let mut base = Url::parse(&cfg.url).context("invalid SUPABASE_URL")?;
    let scheme = match base.scheme() {
        "https" => "wss",
        "http" => "ws",
        other => return Err(anyhow::anyhow!("unsupported supabase url scheme: {other}")),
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

fn record_text<'a>(record: &'a Value, key: &str) -> &'a str {
    record
        .get(key)
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
}
fn command_token_from_record(record: &Value) -> &str {
    let explicit_token = record_text(record, "command_token");
    if !explicit_token.is_empty() {
        explicit_token
    } else {
        let updated_at = record_text(record, "updated_at");
        if !updated_at.is_empty() {
            updated_at
        } else {
            record_text(record, "command")
        }
    }
}

fn build_watchdog_task(record: &Value) -> Option<WatchdogTask> {
    let command = record_text(record, "command");
    if command.is_empty() {
        return None;
    }
    let device_id = record_text(record, "device_id").to_string();
    let command_token = command_token_from_record(record);
    if record_text(record, "running_command_token") == command_token {
        return None;
    }
    let command_id = if !device_id.is_empty() {
        format!("{device_id}:{command_token}")
    } else {
        command_token.to_string()
    };
    Some(WatchdogTask {
        command_id,
        device_id,
        command: command.to_string(),
        command_token: command_token.to_string(),
    })
}

fn build_claimed_watchdog_task(record: &Value) -> Option<WatchdogTask> {
    let command = record_text(record, "command");
    if command.is_empty() {
        return None;
    }
    let running_token = record_text(record, "running_command_token");
    if running_token.is_empty() {
        return None;
    }
    let device_id = record_text(record, "device_id").to_string();
    let command_id = if !device_id.is_empty() {
        format!("{device_id}:{running_token}")
    } else {
        running_token.to_string()
    };
    Some(WatchdogTask {
        command_id,
        device_id,
        command: command.to_string(),
        command_token: running_token.to_string(),
    })
}

fn record_requests_stop(record: &Value, active_started_at: &str) -> bool {
    let stop_requested_at = record_text(record, "stop_requested_at");
    if stop_requested_at.is_empty() || active_started_at.trim().is_empty() {
        return false;
    }
    let Ok(stop_at) = DateTime::parse_from_rfc3339(stop_requested_at) else {
        return false;
    };
    let Ok(started_at) = DateTime::parse_from_rfc3339(active_started_at) else {
        return false;
    };
    stop_at > started_at
}

fn prepare_shell_task(command: &str, euid: u32) -> String {
    let sudo_function = if euid == 0 {
        "sudo() { command \"$@\"; };"
    } else {
        "sudo() { command sudo -n \"$@\"; };"
    };
    format!("{sudo_function} {command}")
}

fn current_euid() -> u32 {
    unsafe { libc::geteuid() }
}

fn set_child_process_group() -> std::io::Result<()> {
    let rc = unsafe { libc::setpgid(0, 0) };
    if rc == 0 {
        Ok(())
    } else {
        Err(std::io::Error::last_os_error())
    }
}

fn kill_process_group(pid: u32) {
    unsafe {
        libc::killpg(pid as libc::pid_t, libc::SIGKILL);
    }
}

fn read_pipe_to_string<R: Read + Send + 'static>(mut reader: R) -> thread::JoinHandle<String> {
    thread::spawn(move || {
        let mut out = String::new();
        let _ = reader.read_to_string(&mut out);
        out
    })
}

fn execute_task_until_stopped(
    command: &str,
    cwd: &Path,
    stop_rx: &mpsc::Receiver<TaskInterrupt>,
) -> Result<WatchdogResult> {
    let started_at = utc_now_iso();
    let shell_command = prepare_shell_task(command, current_euid());
    let mut child = unsafe {
        let mut cmd = Command::new("/bin/sh");
        cmd.arg("-c")
            .arg(shell_command)
            .current_dir(cwd)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .pre_exec(set_child_process_group);
        cmd.spawn()
    }
    .with_context(|| format!("failed to run command: {command}"))?;

    let stdout_thread = child.stdout.take().map(read_pipe_to_string);
    let stderr_thread = child.stderr.take().map(read_pipe_to_string);
    let mut stopped = false;
    let status_code;
    loop {
        if let Some(status) = child.try_wait()? {
            status_code = status.code().unwrap_or(1);
            break;
        }
        match stop_rx.try_recv() {
            Ok(TaskInterrupt::Stop) | Err(mpsc::TryRecvError::Disconnected) => {
                stopped = true;
                kill_process_group(child.id());
                let _ = child.kill();
                let _ = child.wait();
                status_code = STOPPED_STATUS_CODE;
                break;
            }
            Err(mpsc::TryRecvError::Empty) => {}
        }
        thread::sleep(Duration::from_millis(20));
    }

    let stdout = stdout_thread
        .map(|h| h.join().unwrap_or_default())
        .unwrap_or_default();
    let stderr = stderr_thread
        .map(|h| h.join().unwrap_or_default())
        .unwrap_or_default();

    Ok(WatchdogResult {
        command: command.to_string(),
        status_code,
        stdout,
        stderr,
        stopped,
        started_at,
        finished_at: utc_now_iso(),
    })
}

fn spawn_task_executor(
    task: WatchdogTask,
    cwd: PathBuf,
) -> (mpsc::Sender<TaskInterrupt>, mpsc::Receiver<WatchdogResult>) {
    let (stop_tx, stop_rx) = mpsc::channel();
    let (result_tx, result_rx) = mpsc::channel();
    thread::spawn(move || {
        let result = match execute_task_until_stopped(&task.command, &cwd, &stop_rx) {
            Ok(v) => v,
            Err(e) => WatchdogResult {
                command: task.command.clone(),
                status_code: 1,
                stdout: String::new(),
                stderr: e.to_string(),
                stopped: false,
                started_at: utc_now_iso(),
                finished_at: utc_now_iso(),
            },
        };
        let _ = result_tx.send(result);
    });
    (stop_tx, result_rx)
}

fn fetch_current_watchdog_record(client: &Client, cfg: &SupabaseConfig) -> Result<Option<Value>> {
    let mut url = watchdog_row_url(cfg)?;
    url.query_pairs_mut().append_pair(
        "select",
        "device_id,command,command_token,running_command_token,started_at,stop_requested_at,updated_at,last_update_source",
    );
    let rows: Vec<Value> = client
        .get(url)
        .header("apikey", &cfg.key)
        .header("Authorization", format!("Bearer {}", cfg.key))
        .send()?
        .error_for_status()?
        .json()?;
    Ok(rows.into_iter().next())
}

fn start_task(client: &Client, cfg: &WorkerConfig, task: WatchdogTask) -> Option<RunningTask> {
    let started_at = utc_now_iso();
    if let Err(e) = update_watchdog_claim(client, &cfg.supabase, &task, &started_at) {
        eprintln!("watchdog: task claim failed: {e}");
        return None;
    }
    let (stop_tx, result_rx) = spawn_task_executor(task.clone(), cfg.repo_root.clone());
    Some(RunningTask {
        task,
        started_at,
        stop_tx,
        result_rx,
    })
}

fn upload_result_log(
    client: &Client,
    cfg: &WorkerConfig,
    task: &WatchdogTask,
    result: &WatchdogResult,
) -> String {
    let archive = match write_log_archive(result, &cfg.log_dir, &task.command_id, &task.device_id) {
        Ok(v) => v,
        Err(e) => {
            eprintln!("watchdog: failed to write log archive: {e}");
            return String::new();
        }
    };
    let fallback = archive
        .path
        .file_name()
        .and_then(|v| v.to_str())
        .unwrap_or(&archive.log_name)
        .to_string();
    let log_id = log_id_for_archive(&archive.path);
    match upload_archive(
        client,
        &archive.path,
        &cfg.upload_url,
        &log_id,
        &task.device_id,
        &task.command_id,
    ) {
        Ok(file_url) if !file_url.is_empty() => file_url,
        Ok(_) => fallback,
        Err(e) => {
            eprintln!("watchdog: log upload failed: {e}");
            fallback
        }
    }
}

fn finish_task(client: &Client, cfg: &WorkerConfig, running: RunningTask, result: WatchdogResult) {
    let status_code = result.status_code;
    let log_filename = upload_result_log(client, cfg, &running.task, &result);
    if let Err(e) = update_watchdog_completion_guarded(
        client,
        &cfg.supabase,
        &running.task,
        status_code,
        &log_filename,
    ) {
        eprintln!("watchdog: task completion update failed: {e}");
    }
}

fn clear_abandoned_claim(
    client: &Client,
    cfg: &WorkerConfig,
    task: &WatchdogTask,
    clear_command: bool,
) {
    let now = utc_now_iso();
    let result = WatchdogResult {
        command: task.command.clone(),
        status_code: STOPPED_STATUS_CODE,
        stdout: String::new(),
        stderr: "watchdog restarted while command was already claimed; command not rerun"
            .to_string(),
        stopped: true,
        started_at: now.clone(),
        finished_at: now,
    };
    let log_filename = upload_result_log(client, cfg, task, &result);
    if let Err(e) = update_watchdog_abandoned_claim(
        client,
        &cfg.supabase,
        task,
        result.status_code,
        &log_filename,
        clear_command,
    ) {
        eprintln!("watchdog: abandoned claim cleanup failed: {e}");
    }
}

fn process_worker_message(
    client: &Client,
    cfg: &WorkerConfig,
    message: WorkerMessage,
    running: &mut Option<RunningTask>,
    pending: &mut Option<WatchdogTask>,
) {
    let WorkerMessage::Record(record) = message;
    let source = record_text(&record, "last_update_source");
    if running.is_none() && pending.is_none() {
        if let Some(task) = build_claimed_watchdog_task(&record) {
            let has_newer_command = command_token_from_record(&record) != task.command_token;
            clear_abandoned_claim(client, cfg, &task, !has_newer_command);
            if has_newer_command {
                if let Some(next_task) = build_watchdog_task(&record) {
                    *running = start_task(client, cfg, next_task);
                }
            }
            return;
        }
    }
    if should_filter_watchdog_echo(source, &cfg.supabase.device_id) {
        return;
    }
    if let Some(current) = running.as_ref() {
        if record_requests_stop(&record, &current.started_at) {
            let _ = current.stop_tx.send(TaskInterrupt::Stop);
            return;
        }
    }
    let Some(task) = build_watchdog_task(&record) else {
        return;
    };
    if let Some(current) = running.as_ref() {
        if current.task.command_token != task.command_token {
            let _ = current.stop_tx.send(TaskInterrupt::Stop);
            *pending = Some(task);
        }
        return;
    }
    *running = start_task(client, cfg, task);
}

fn run_task_worker(rx: mpsc::Receiver<WorkerMessage>, client: Client, cfg: WorkerConfig) {
    let mut running: Option<RunningTask> = None;
    let mut pending: Option<WatchdogTask> = None;
    loop {
        if let Some(current) = running.take() {
            match current.result_rx.try_recv() {
                Ok(result) => {
                    finish_task(&client, &cfg, current, result);
                    if let Some(task) = pending.take() {
                        running = start_task(&client, &cfg, task);
                    }
                }
                Err(mpsc::TryRecvError::Empty) => {
                    running = Some(current);
                }
                Err(mpsc::TryRecvError::Disconnected) => {}
            }
        }
        match rx.recv_timeout(Duration::from_millis(20)) {
            Ok(message) => {
                process_worker_message(&client, &cfg, message, &mut running, &mut pending);
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {}
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
        }
    }
}

fn safe_name(value: &str) -> String {
    let out: String = value
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || ch == '-' || ch == '_' || ch == '.' {
                ch
            } else {
                '_'
            }
        })
        .collect();
    let trimmed = out.trim_matches('_');
    if trimmed.is_empty() {
        "command".to_string()
    } else {
        trimmed.to_string()
    }
}

fn write_log_archive(
    result: &WatchdogResult,
    log_dir: &Path,
    command_id: &str,
    device_id: &str,
) -> Result<LogArchive> {
    fs::create_dir_all(log_dir)?;
    let base = format!("{}-{}", safe_name(device_id), safe_name(command_id));
    let log_name = format!("{base}.log");
    let archive_path = log_dir.join(format!("{base}.tar.gz"));
    let log_path = log_dir.join(&log_name);
    let payload = json!({
        "device_id": device_id,
        "command_id": command_id,
        "command": result.command,
        "status_code": result.status_code,
        "stopped": result.stopped,
        "started_at": result.started_at,
        "finished_at": result.finished_at,
    });
    {
        let mut file = File::create(&log_path)?;
        writeln!(file, "{}", serde_json::to_string_pretty(&payload)?)?;
        writeln!(file, "\n--- stdout ---")?;
        write!(file, "{}", result.stdout)?;
        writeln!(file, "\n\n--- stderr ---")?;
        write!(file, "{}", result.stderr)?;
    }

    let tar_gz = File::create(&archive_path)?;
    let enc = GzEncoder::new(tar_gz, Compression::default());
    let mut tar = Builder::new(enc);
    tar.append_path_with_name(&log_path, &log_name)?;
    tar.finish()?;
    let _ = fs::remove_file(&log_path);

    Ok(LogArchive {
        path: archive_path,
        log_name,
    })
}

fn log_id_for_archive(path: &Path) -> String {
    let name = path
        .file_name()
        .and_then(|v| v.to_str())
        .unwrap_or("command");
    name.strip_suffix(".tar.gz")
        .unwrap_or_else(|| {
            Path::new(name)
                .file_stem()
                .and_then(|v| v.to_str())
                .unwrap_or(name)
        })
        .to_string()
}

fn parse_upload_file_url(payload: &str) -> Result<String> {
    let parsed: UploadResponse = serde_json::from_str(payload)?;
    Ok(parsed
        .data
        .and_then(|d| d.file_url)
        .unwrap_or_default()
        .trim()
        .to_string())
}

fn upload_archive(
    client: &Client,
    archive_path: &Path,
    upload_url: &str,
    log_id: &str,
    device_id: &str,
    command_id: &str,
) -> Result<String> {
    let metadata = json!({
        "command_id": command_id,
        "reason": "engineer requested logs",
        "log_range": "latest",
    })
    .to_string();
    let file_name = archive_path
        .file_name()
        .and_then(|v| v.to_str())
        .unwrap_or("command.tar.gz")
        .to_string();
    let mut form = multipart::Form::new()
        .text("log_id", log_id.to_string())
        .text("device_id", device_id.to_string())
        .text("event", "engineer_command")
        .text("metadata", metadata)
        .part(
            "file",
            multipart::Part::file(archive_path)?
                .file_name(file_name)
                .mime_str("application/gzip")?,
        );
    if let Ok(version) = env::var("DARTSNUT_FIRMWARE_VERSION") {
        if !version.trim().is_empty() {
            form = form.text("device_version", version);
        }
    }
    if let Ok(version) = env::var("DARTSNUT_OS_VERSION") {
        if !version.trim().is_empty() {
            form = form.text("os_version", version);
        }
    }

    let text = client
        .post(upload_url)
        .multipart(form)
        .send()?
        .error_for_status()?
        .text()?;
    parse_upload_file_url(&text)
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

fn run_realtime_loop(worker_cfg: WorkerConfig) -> Result<()> {
    let client = Client::builder()
        .timeout(Duration::from_secs(30))
        .build()
        .context("failed to build http client")?;
    let ws_url = build_realtime_ws_url(&worker_cfg.supabase)?;
    let (worker_tx, worker_rx) = mpsc::channel();
    let (sshx_tx, sshx_rx) = mpsc::channel();
    let worker_client = client.clone();
    let worker_cfg = worker_cfg;
    let worker_loop_cfg = worker_cfg.clone();
    thread::spawn(move || run_task_worker(worker_rx, worker_client, worker_loop_cfg));
    let sshx_client = client.clone();
    let sshx_cfg = worker_cfg.clone();
    thread::spawn(move || run_sshx_worker(sshx_rx, sshx_client, sshx_cfg));
    let mut backoff_seconds = 1u64;
    loop {
        let mut socket = match connect_realtime(ws_url.as_str()) {
            Ok(socket) => socket,
            Err(e) => {
                eprintln!("watchdog: realtime connect failed: {e}");
                thread::sleep(Duration::from_secs(backoff_seconds));
                backoff_seconds = (backoff_seconds * 2).min(30);
                continue;
            }
        };
        backoff_seconds = 1;
        match fetch_current_watchdog_record(&client, &worker_cfg.supabase) {
            Ok(Some(record)) => dispatch_record(
                "remote_device_commands",
                &record,
                &worker_tx,
                &sshx_tx,
            ),
            Ok(None) => {}
            Err(e) => eprintln!("watchdog: current row fetch failed: {e}"),
        }
        match fetch_sshx_row(&client, &worker_cfg.supabase) {
            Ok(Some(record)) => dispatch_record(SSHX_TABLE, &record, &worker_tx, &sshx_tx),
            Ok(None) => {}
            Err(e) => eprintln!("watchdog: sshx row fetch failed: {e}"),
        }
        set_ws_read_timeout(&mut socket, Some(Duration::from_secs(10)));
        let topic = "realtime:public:dartsnut_watchdog";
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
                            "table": "remote_device_commands",
                            "filter": format!("device_id=eq.{}", worker_cfg.supabase.device_id),
                        },
                        {
                            "event": "*",
                            "schema": "public",
                            "table": SSHX_TABLE,
                            "filter": format!("device_id=eq.{}", worker_cfg.supabase.device_id),
                        }
                    ]
                },
                "access_token": worker_cfg.supabase.key,
            },
            "ref": "1",
        });
        if socket
            .send(Message::Text(join_payload.to_string().into()))
            .is_err()
        {
            thread::sleep(Duration::from_secs(backoff_seconds));
            backoff_seconds = (backoff_seconds * 2).min(30);
            continue;
        }

        let mut heartbeat_ref: u64 = 2;
        let mut ticks_since_heartbeat = 0u64;
        let mut heartbeats_unanswered = 0u64;
        loop {
            match socket.read() {
                Ok(Message::Text(text)) => {
                    heartbeats_unanswered = 0;
                    let parsed: Value = match serde_json::from_str(&text) {
                        Ok(v) => v,
                        Err(_) => continue,
                    };
                    if parsed.get("event").and_then(|e| e.as_str()) != Some("postgres_changes") {
                        continue;
                    }
                    let Some(payload) = parsed.get("payload") else {
                        continue;
                    };
                    if let Some(record) = extract_record_from_payload(payload) {
                        let table = payload
                            .get("table")
                            .and_then(|t| t.as_str())
                            .or_else(|| payload.get("data").and_then(|d| d.get("table")).and_then(|t| t.as_str()))
                            .unwrap_or("remote_device_commands");
                        dispatch_record(table, record, &worker_tx, &sshx_tx);
                    }
                }
                Ok(_) => {}
                Err(e) => {
                    if let tungstenite::Error::Io(ioe) = &e {
                        if ioe.kind() == ErrorKind::WouldBlock || ioe.kind() == ErrorKind::TimedOut
                        {
                            ticks_since_heartbeat += 1;
                            if ticks_since_heartbeat >= 3 {
                                ticks_since_heartbeat = 0;
                                if heartbeats_unanswered >= 2 {
                                    eprintln!(
                                        "watchdog: realtime heartbeat unanswered; reconnecting"
                                    );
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
                                    break;
                                }
                                heartbeats_unanswered += 1;
                            }
                            continue;
                        }
                    }
                    eprintln!("watchdog: realtime read error: {e}");
                    break;
                }
            }
        }
        thread::sleep(Duration::from_secs(backoff_seconds));
        backoff_seconds = (backoff_seconds * 2).min(30);
    }
}


const SSHX_TABLE: &str = "remote_device_sshx";
const SSHX_DEFAULT_BIN: &str = "/usr/local/bin/sshx";
const SSHX_DEFAULT_PID_FILE: &str = "/run/dartsnut/sshx.pid";
const SSHX_SESSION_SECS: u64 = 300;
/// sshx claims a link "in under a second", but that is from a workstation with a
/// warm connection; a Pi behind a busy Wi-Fi link can take far longer to reach
/// the nearest relay. This is the failure detector, not an SLA.
const SSHX_LINK_WAIT_SECS: u64 = 60;
const SSHX_TERM_GRACE_MILLIS: u64 = 2000;
/// `curl` against the S3 mirror measured ~45 KB/s on a device over Wi-Fi with a
/// 2.6 MB tarball, so a minute is not a deadline — it is a guaranteed failure.
const SSHX_INSTALL_TIMEOUT_SECS: u64 = 240;
const SSHX_INSTALL_BACKOFF_MAX_SECS: u64 = 60;
const SSHX_STOPPED_STATUS_CODE: i32 = 130;
const SSHX_FAILED_STATUS_CODE: i32 = 1;
const SSHX_INSTALL_SCRIPT: &str = "curl -sSf https://sshx.io/get | sh";

#[derive(Debug)]
enum SshxMessage {
    Record(Value),
}

#[derive(Debug)]
enum SshxInstallEvent {
    AttemptFailed { attempt: i64, error: String },
    Installed,
}

#[derive(Clone, Debug, Default)]
struct SshxRow {
    device_id: String,
    request_token: String,
    state: String,
    link: String,
    started_at: String,
    expires_at: String,
    stop_requested_at: String,
}

fn parse_sshx_row(record: &Value) -> SshxRow {
    SshxRow {
        device_id: record_text(record, "device_id").to_string(),
        request_token: record_text(record, "request_token").to_string(),
        state: record_text(record, "state").to_string(),
        link: record_text(record, "link").to_string(),
        started_at: record_text(record, "started_at").to_string(),
        expires_at: record_text(record, "expires_at").to_string(),
        stop_requested_at: record_text(record, "stop_requested_at").to_string(),
    }
}

/// A stop request only applies to the session it was raised against: a stale
/// `stop_requested_at` from an earlier session must not kill a fresh one.
fn sshx_stop_applies(row: &SshxRow, local_started_at: &str) -> bool {
    let started_at = if local_started_at.trim().is_empty() {
        row.started_at.as_str()
    } else {
        local_started_at
    };
    let record = json!({ "stop_requested_at": row.stop_requested_at });
    record_requests_stop(&record, started_at)
}

/// The row is the source of truth for what a client can already see: if it
/// already carries this session's link and expiry, republishing would only
/// churn `updated_at`. `expires_at` is compared as an instant because Postgres
/// and chrono disagree on spelling (`+00:00` vs `Z`).
fn sshx_link_already_published(row: &SshxRow, link: &str, expires_at: &str) -> bool {
    if row.state != "running" || row.link != link {
        return false;
    }
    let Ok(remote) = DateTime::parse_from_rfc3339(&row.expires_at) else {
        return false;
    };
    let Ok(local) = DateTime::parse_from_rfc3339(expires_at) else {
        return false;
    };
    remote == local
}

fn sshx_bin_path() -> PathBuf {
    env::var("DARTSNUT_SSHX_BIN")
        .ok()
        .filter(|v| !v.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(SSHX_DEFAULT_BIN))
}

fn sshx_pid_file_path() -> PathBuf {
    env::var("DARTSNUT_SSHX_PID_FILE")
        .ok()
        .filter(|v| !v.trim().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(SSHX_DEFAULT_PID_FILE))
}

fn sshx_session_secs() -> u64 {
    env::var("DARTSNUT_SSHX_SESSION_SECS")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .filter(|secs| *secs > 0)
        .unwrap_or(SSHX_SESSION_SECS)
}

/// The installer pipes into `sh`, so its exit status is `sh`'s, not `curl`'s: a
/// failed download exits 0 with no binary on disk. The binary is the only
/// trustworthy success signal.
fn sshx_installed(bin: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    match fs::metadata(bin) {
        Ok(meta) => meta.is_file() && (meta.permissions().mode() & 0o111) != 0,
        Err(_) => false,
    }
}

fn sshx_should_accept_request(row: &SshxRow, handled_token: &str) -> bool {
    row.state == "requested"
        && !row.request_token.is_empty()
        && row.request_token.as_str() != handled_token
}

fn sshx_patch_source(device_id: &str) -> String {
    watchdog_source(device_id)
}

fn sshx_accept_patch(device_id: &str, request_token: &str, requested_at: &str) -> Value {
    json!({
        "request_token": request_token,
        "state": "installing",
        "link": "",
        "status_code": Value::Null,
        "requested_at": requested_at,
        "started_at": Value::Null,
        "expires_at": Value::Null,
        "ended_at": Value::Null,
        "last_update_source": sshx_patch_source(device_id),
    })
}

fn sshx_running_patch(device_id: &str, link: &str, started_at: &str, expires_at: &str) -> Value {
    json!({
        "state": "running",
        "link": link,
        "status_code": Value::Null,
        "started_at": started_at,
        "expires_at": expires_at,
        "ended_at": Value::Null,
        "last_update_source": sshx_patch_source(device_id),
    })
}

fn sshx_terminal_patch(device_id: &str, state: &str, status_code: i32, ended_at: &str) -> Value {
    json!({
        "state": state,
        "status_code": status_code,
        "ended_at": ended_at,
        "last_update_source": sshx_patch_source(device_id),
    })
}

fn sshx_install_failure_patch(device_id: &str, attempt: i64, error: &str) -> Value {
    json!({
        "install_attempts": attempt,
        "last_install_error": error,
        "last_update_source": sshx_patch_source(device_id),
    })
}

fn sshx_row_url(cfg: &SupabaseConfig, request_token: Option<&str>) -> Result<Url> {
    let mut url = Url::parse(&format!(
        "{}/rest/v1/{SSHX_TABLE}",
        cfg.url.trim_end_matches('/')
    ))
    .context("invalid remote_device_sshx url")?;
    url.query_pairs_mut()
        .append_pair("device_id", &format!("eq.{}", cfg.device_id));
    if let Some(token) = request_token.filter(|t| !t.is_empty()) {
        url.query_pairs_mut()
            .append_pair("request_token", &format!("eq.{token}"));
    }
    Ok(url)
}

fn fetch_sshx_row(client: &Client, cfg: &SupabaseConfig) -> Result<Option<Value>> {
    let mut url = sshx_row_url(cfg, None)?;
    url.query_pairs_mut().append_pair(
        "select",
        "device_id,request_token,state,link,status_code,install_attempts,last_install_error,requested_at,started_at,expires_at,ended_at,stop_requested_at,updated_at,last_update_source",
    );
    let rows: Vec<Value> = client
        .get(url)
        .header("apikey", &cfg.key)
        .header("Authorization", format!("Bearer {}", cfg.key))
        .send()?
        .error_for_status()?
        .json()?;
    Ok(rows.into_iter().next())
}

fn create_sshx_row(client: &Client, cfg: &SupabaseConfig) -> Result<()> {
    client
        .post(format!(
            "{}/rest/v1/{SSHX_TABLE}",
            cfg.url.trim_end_matches('/')
        ))
        .header("apikey", &cfg.key)
        .header("Authorization", format!("Bearer {}", cfg.key))
        .header("Content-Type", "application/json")
        .header("Prefer", "resolution=merge-duplicates,return=minimal")
        .json(&json!({ "device_id": cfg.device_id }))
        .send()?
        .error_for_status()?;
    Ok(())
}

fn patch_sshx_row(
    client: &Client,
    cfg: &SupabaseConfig,
    patch: &Value,
    request_token: Option<&str>,
) -> Result<()> {
    client
        .patch(sshx_row_url(cfg, request_token)?)
        .header("apikey", &cfg.key)
        .header("Authorization", format!("Bearer {}", cfg.key))
        .header("Content-Type", "application/json")
        .header("Prefer", "return=minimal")
        .json(patch)
        .send()?
        .error_for_status()?;
    Ok(())
}

/// Runs the upstream installer once, bounded by a deadline so a stalled `curl`
/// cannot wedge the retry loop.
///
/// The returned `Result` is advisory only: the pipeline masks `curl`'s status,
/// and the installer's own stderr is never empty in practice (it is mostly a
/// progress meter). Callers decide success by re-checking the binary, so an
/// `Ok` here means "nothing diagnosable went wrong", not "sshx is installed".
fn run_sshx_installer(script: &str) -> Result<()> {
    let mut child = unsafe {
        let mut cmd = Command::new("/bin/sh");
        cmd.arg("-c")
            .arg(script)
            .current_dir("/")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .pre_exec(set_child_process_group);
        cmd.spawn()
    }
    .context("failed to run sshx installer")?;
    let stderr_thread = child.stderr.take().map(read_pipe_to_string);
    let deadline = Instant::now() + Duration::from_secs(SSHX_INSTALL_TIMEOUT_SECS);
    loop {
        if child.try_wait()?.is_some() {
            break;
        }
        if Instant::now() >= deadline {
            kill_process_group(child.id());
            let _ = child.kill();
            let _ = child.wait();
            if let Some(handle) = stderr_thread {
                let _ = handle.join();
            }
            return Err(anyhow::anyhow!(
                "sshx installer timed out after {SSHX_INSTALL_TIMEOUT_SECS}s"
            ));
        }
        thread::sleep(Duration::from_millis(100));
    }
    let stderr = stderr_thread
        .map(|h| h.join().unwrap_or_default())
        .unwrap_or_default();
    match summarize_installer_stderr(&stderr) {
        Some(message) => Err(anyhow::anyhow!("{message}")),
        None => Ok(()),
    }
}

/// The upstream installer runs its own unquiet `curl`, so its stderr is mostly
/// a progress meter with ANSI escapes and carriage returns. Keep the tail that
/// actually says something — those are the lines that explain a failure.
fn summarize_installer_stderr(raw: &str) -> Option<String> {
    let stripped = raw
        .replace('\u{1b}', "")
        .replace('\r', "\n")
        .replace('\u{0007}', "");
    let lines: Vec<&str> = stripped
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .filter(|line| {
            !line.contains("% Total") && !line.contains("Dload") && !line.contains("Speed")
        })
        .collect();
    if lines.is_empty() {
        return None;
    }
    let tail = lines[lines.len().saturating_sub(5)..].join(" | ");
    Some(tail.chars().take(400).collect())
}

/// Retries until the binary exists, independent of any request lifecycle: the
/// install is a device capability, not a property of the request that happened
/// to ask first.
fn spawn_sshx_install_thread(
    bin: PathBuf,
    script: String,
) -> mpsc::Receiver<SshxInstallEvent> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let mut attempt: i64 = 0;
        let mut backoff_seconds = 1u64;
        loop {
            attempt += 1;
            let error = match run_sshx_installer(&script) {
                Ok(()) => None,
                Err(e) => Some(e.to_string()),
            };
            if sshx_installed(&bin) {
                let _ = tx.send(SshxInstallEvent::Installed);
                return;
            }
            let message = error.unwrap_or_else(|| {
                format!("installer exited without creating {}", bin.display())
            });
            eprintln!("watchdog: sshx install attempt {attempt} failed: {message}");
            if tx
                .send(SshxInstallEvent::AttemptFailed {
                    attempt,
                    error: message,
                })
                .is_err()
            {
                return;
            }
            thread::sleep(Duration::from_secs(backoff_seconds));
            backoff_seconds = (backoff_seconds * 2).min(SSHX_INSTALL_BACKOFF_MAX_SECS);
        }
    });
    rx
}

struct SshxSession {
    child: Child,
    pgid: u32,
    link_rx: mpsc::Receiver<String>,
    link: Option<String>,
    started_at: String,
    expires_at: String,
    spawned: Instant,
    deadline: Instant,
    pid_file: PathBuf,
}

fn process_comm(pid: u32) -> Option<String> {
    fs::read_to_string(format!("/proc/{pid}/comm"))
        .ok()
        .map(|raw| raw.trim().to_string())
}

impl SshxSession {
    fn has_expired(&self) -> bool {
        Instant::now() >= self.deadline
    }

    fn link_wait_elapsed(&self) -> bool {
        self.spawned.elapsed() >= Duration::from_secs(SSHX_LINK_WAIT_SECS)
    }

    fn try_read_link(&mut self) -> Option<String> {
        if self.link.is_some() {
            return None;
        }
        match self.link_rx.try_recv() {
            Ok(line) => {
                let trimmed = line.trim().to_string();
                if trimmed.is_empty() {
                    None
                } else {
                    self.link = Some(trimmed.clone());
                    Some(trimmed)
                }
            }
            Err(_) => None,
        }
    }

    fn has_exited(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(Some(_)))
    }
}

fn write_sshx_pid_file(path: &Path, pid: u32) -> Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let mut file = File::create(path)?;
    writeln!(file, "{pid}")?;
    Ok(())
}

fn read_sshx_pid_file(path: &Path) -> Option<u32> {
    fs::read_to_string(path)
        .ok()
        .and_then(|raw| raw.trim().parse::<u32>().ok())
}

fn spawn_sshx_session(bin: &Path, pid_file: &Path) -> Result<SshxSession> {
    let (line_tx, line_rx) = mpsc::channel();
    let mut child = unsafe {
        let mut cmd = Command::new(bin);
        cmd.arg("-q")
            .current_dir("/")
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .pre_exec(set_child_process_group);
        cmd.spawn()
    }
    .with_context(|| format!("failed to start {}", bin.display()))?;
    let pgid = child.id();
    let stderr_thread = child.stderr.take().map(read_pipe_to_string);
    if let Some(stdout) = child.stdout.take() {
        use std::io::BufRead;
        thread::spawn(move || {
            let reader = std::io::BufReader::new(stdout);
            for line in reader.lines().map_while(Result::ok) {
                if line_tx.send(line).is_err() {
                    return;
                }
            }
        });
    }
    thread::spawn(move || {
        let stderr = stderr_thread
            .map(|h| h.join().unwrap_or_default())
            .unwrap_or_default();
        let trimmed = stderr.trim();
        if !trimmed.is_empty() {
            eprintln!("watchdog: sshx stderr: {trimmed}");
        }
    });
    let pid_file = pid_file.to_path_buf();
    if let Err(e) = write_sshx_pid_file(&pid_file, pgid) {
        eprintln!("watchdog: failed to write sshx pid file: {e}");
    }
    let started = Utc::now();
    let session_secs = sshx_session_secs();
    let spawned = Instant::now();
    Ok(SshxSession {
        child,
        pgid,
        link_rx: line_rx,
        link: None,
        started_at: started.to_rfc3339(),
        expires_at: (started + chrono::Duration::seconds(session_secs as i64)).to_rfc3339(),
        spawned,
        deadline: spawned + Duration::from_secs(session_secs),
        pid_file,
    })
}

/// SIGTERM first: sshx holds a TLS session and a PTY, and a bare SIGKILL leaves
/// the relay to time the session out server-side.
fn terminate_sshx_session(mut session: SshxSession) {
    unsafe {
        libc::killpg(session.pgid as libc::pid_t, libc::SIGTERM);
    }
    let grace = Instant::now() + Duration::from_millis(SSHX_TERM_GRACE_MILLIS);
    while Instant::now() < grace {
        if session.has_exited() {
            break;
        }
        thread::sleep(Duration::from_millis(50));
    }
    kill_process_group(session.pgid);
    let _ = session.child.kill();
    let _ = session.child.wait();
    let _ = fs::remove_file(&session.pid_file);
}

/// A rebooted device leaves a stale pid file behind, and once pid numbers wrap
/// that number can belong to something else entirely. Only signal a process
/// group whose `comm` still says `sshx`; either way the file is spent, so a
/// `Some` here means "a session was lost", not "a process was killed".
fn reap_stale_sshx(pid_file: &Path) -> Option<u32> {
    let pid = read_sshx_pid_file(pid_file)?;
    let comm = process_comm(pid);
    if comm.as_deref() == Some("sshx") {
        kill_process_group(pid);
        eprintln!("watchdog: reaped stale sshx session group {pid}");
    } else {
        eprintln!("watchdog: discarded stale sshx pid file for {pid} (comm={comm:?})");
    }
    let _ = fs::remove_file(pid_file);
    Some(pid)
}

struct SshxSupervisor {
    client: Client,
    cfg: WorkerConfig,
    session: Option<SshxSession>,
    install_rx: Option<mpsc::Receiver<SshxInstallEvent>>,
    last_row: SshxRow,
    handled_request_token: String,
    handled_running_token: String,
}

impl SshxSupervisor {
    fn new(client: Client, cfg: WorkerConfig) -> Self {
        let pid_file = sshx_pid_file_path();
        let reaped = reap_stale_sshx(&pid_file);
        let supervisor = SshxSupervisor {
            client,
            cfg,
            session: None,
            install_rx: None,
            last_row: SshxRow::default(),
            handled_request_token: String::new(),
            handled_running_token: String::new(),
        };
        if reaped.is_some() {
            let ended_at = utc_now_iso();
            let patch = sshx_terminal_patch(
                &supervisor.cfg.supabase.device_id,
                "expired",
                SSHX_STOPPED_STATUS_CODE,
                &ended_at,
            );
            if let Err(e) = patch_sshx_row(
                &supervisor.client,
                &supervisor.cfg.supabase,
                &patch,
                None,
            ) {
                eprintln!("watchdog: failed to clear reaped sshx row: {e}");
            }
        }
        supervisor
    }

    fn patch(&self, patch: &Value, request_token: Option<&str>) -> Result<()> {
        match patch_sshx_row(&self.client, &self.cfg.supabase, patch, request_token) {
            Ok(()) => Ok(()),
            Err(e) => {
                eprintln!("watchdog: sshx row update failed: {e}");
                Err(e)
            }
        }
    }

    fn finish_session(&mut self, state: &str, status_code: i32) {
        self.finish_session_with(state, status_code, None);
    }

    /// Ends the local session and records the outcome. Every exit path runs
    /// through here, so the log line is the one place an operator can see why
    /// a session ended -- a client-requested stop is otherwise silent, since it
    /// is driven by a row update rather than by the process itself.
    fn finish_session_with(&mut self, state: &str, status_code: i32, error: Option<&str>) {
        let request_token = self.handled_request_token.clone();
        let pgid = self.session.as_ref().map(|s| s.pgid);
        if let Some(session) = self.session.take() {
            terminate_sshx_session(session);
        }
        let ended_at = utc_now_iso();
        match (pgid, error) {
            (Some(pgid), Some(message)) => {
                eprintln!("watchdog: sshx session {state} (group {pgid}, status {status_code}): {message}");
            }
            (Some(pgid), None) => {
                eprintln!("watchdog: sshx session {state} (group {pgid}, status {status_code})");
            }
            (None, Some(message)) => {
                eprintln!("watchdog: sshx session {state} (status {status_code}): {message}");
            }
            (None, None) => {
                eprintln!("watchdog: sshx session {state} (status {status_code})");
            }
        }
        let mut patch =
            sshx_terminal_patch(&self.cfg.supabase.device_id, state, status_code, &ended_at);
        if let Some(message) = error {
            patch["last_install_error"] = Value::String(message.to_string());
        }
        if let Err(e) = self.patch(&patch, Some(&request_token)) {
            // The local process is already gone, so a failed write leaves the
            // row claiming a session that no longer exists. Reaping covers it
            // on the next watchdog start, but the cause belongs in the log.
            eprintln!("watchdog: failed to record sshx {state} state: {e}");
        }
    }

    fn start_install(&mut self) {
        if self.install_rx.is_some() {
            return;
        }
        eprintln!("watchdog: sshx not installed; starting installer retry loop");
        self.install_rx = Some(spawn_sshx_install_thread(
            sshx_bin_path(),
            SSHX_INSTALL_SCRIPT.to_string(),
        ));
    }

    fn start_session(&mut self) {
        let bin = sshx_bin_path();
        let pid_file = sshx_pid_file_path();
        match spawn_sshx_session(&bin, &pid_file) {
            Ok(session) => {
                eprintln!("watchdog: sshx session started (group {})", session.pgid);
                self.session = Some(session);
            }
            Err(e) => {
                eprintln!("watchdog: sshx session failed to start: {e}");
                self.finish_session_with(
                    "failed",
                    SSHX_FAILED_STATUS_CODE,
                    Some(&e.to_string()),
                );
            }
        }
    }

    fn handle_record(&mut self, record: &Value) {
        let row = parse_sshx_row(record);
        if !row.device_id.is_empty() && row.device_id != self.cfg.supabase.device_id {
            return;
        }
        let row = if row.device_id.is_empty() {
            SshxRow {
                device_id: self.cfg.supabase.device_id.clone(),
                ..row
            }
        } else {
            row
        };
        self.last_row = row.clone();
        if self.session.is_some()
            && !self.handled_request_token.is_empty()
            && row.request_token != self.handled_request_token
        {
            self.finish_session("stopped", SSHX_STOPPED_STATUS_CODE);
        }

        let started_at = self.session_started_at();
        if self.session.is_some() && sshx_stop_applies(&row, &started_at) {
            self.finish_session("stopped", SSHX_STOPPED_STATUS_CODE);
            return;
        }

        // The echo filter deliberately sits *after* the accept branch: the
        // watchdog only ever writes `installing`, `running`, and the terminal
        // states, so a `requested` row with an unhandled token cannot be our
        // own echo. Filtering first would discard every request that follows a
        // session, because each terminal patch leaves `last_update_source` set
        // to our source.

        if sshx_should_accept_request(&row, &self.handled_request_token) {
            self.handled_request_token = row.request_token.clone();
            let requested_at = utc_now_iso();
            let accept = sshx_accept_patch(
                &self.cfg.supabase.device_id,
                &row.request_token,
                &requested_at,
            );
            if self.patch(&accept, Some(&row.request_token)).is_err() {
                return;
            }
            if sshx_installed(&sshx_bin_path()) {
                self.start_session();
            } else {
                self.start_install();
            }
            return;
        }

        if should_filter_watchdog_echo(
            record_text(record, "last_update_source"),
            &self.cfg.supabase.device_id,
        ) {
            return;
        }

        if row.state == "installing" {
            // A restart mid-install keeps the request alive: the row is still
            // ours, so re-adopt the token instead of stranding it in a state
            // the client will never write again.
            if let Some(token) = Some(row.request_token.as_str()).filter(|t| !t.is_empty()) {
                self.handled_request_token = token.to_string();
            }
            if sshx_installed(&sshx_bin_path()) {
                if self.session.is_none() && !self.handled_request_token.is_empty() {
                    self.start_session();
                }
            } else {
                self.start_install();
            }
            return;
        }

        if row.state == "running"
            && self.session.is_none()
            && row.request_token.as_str() != self.handled_running_token
        {
            // The claim belongs to a process that no longer exists locally: a
            // restart before the pid file landed, or a crash. Do not adopt it.
            self.handled_running_token = row.request_token.clone();
            let ended_at = utc_now_iso();
            let patch = sshx_terminal_patch(
                &self.cfg.supabase.device_id,
                "expired",
                SSHX_STOPPED_STATUS_CODE,
                &ended_at,
            );
            let _ = self.patch(&patch, Some(&row.request_token));
        }
    }

    fn session_started_at(&self) -> String {
        self.session
            .as_ref()
            .map(|s| s.started_at.clone())
            .unwrap_or_default()
    }

    fn drain_install_events(&mut self) {
        let Some(rx) = self.install_rx.as_ref() else {
            return;
        };
        let mut events = Vec::new();
        loop {
            match rx.try_recv() {
                Ok(event) => events.push(event),
                Err(mpsc::TryRecvError::Empty) => break,
                Err(mpsc::TryRecvError::Disconnected) => break,
            }
        }
        for event in events {
            match event {
                SshxInstallEvent::AttemptFailed { attempt, error } => {
                    let patch =
                        sshx_install_failure_patch(&self.cfg.supabase.device_id, attempt, &error);
                    let _ = self.patch(&patch, None);
                }
                SshxInstallEvent::Installed => {
                    eprintln!("watchdog: sshx installed");
                    self.install_rx = None;
                    if !self.handled_request_token.is_empty() && self.session.is_none() {
                        self.start_session();
                    }
                }
            }
        }
    }

    fn poll_session(&mut self) {
        let outcome = match self.session.as_mut() {
            None => return,
            Some(session) => {
                if let Some(link) = session.try_read_link() {
                    Some(PollOutcome::PublishLink {
                        link,
                        started_at: session.started_at.clone(),
                        expires_at: session.expires_at.clone(),
                    })
                } else if session.link.is_none() && session.link_wait_elapsed() {
                    Some(PollOutcome::Failed)
                } else if session.link.is_none() {
                    None
                } else if session.has_expired() {
                    Some(PollOutcome::Expired)
                } else if session.has_exited() {
                    Some(PollOutcome::Exited)
                } else {
                    None
                }
            }
        };
        match outcome {
            None => {}
            Some(PollOutcome::PublishLink {
                link,
                started_at,
                expires_at,
            }) => {
                if sshx_link_already_published(&self.last_row, &link, &expires_at) {
                    return;
                }
                eprintln!("watchdog: sshx link published");
                let patch = sshx_running_patch(
                    &self.cfg.supabase.device_id,
                    &link,
                    &started_at,
                    &expires_at,
                );
                let request_token = self.handled_request_token.clone();
                let _ = self.patch(&patch, Some(&request_token));
            }
            Some(PollOutcome::Failed) => {
                self.finish_session_with(
                    "failed",
                    SSHX_FAILED_STATUS_CODE,
                    Some("sshx did not print a link before the timeout"),
                );
            }
            Some(PollOutcome::Expired) => {
                self.finish_session("expired", 0);
            }
            Some(PollOutcome::Exited) => {
                self.finish_session_with(
                    "stopped",
                    SSHX_STOPPED_STATUS_CODE,
                    Some("sshx exited before its deadline"),
                );
            }
        }
    }
}

enum PollOutcome {
    PublishLink {
        link: String,
        started_at: String,
        expires_at: String,
    },
    Failed,
    Expired,
    Exited,
}

fn run_sshx_worker(rx: mpsc::Receiver<SshxMessage>, client: Client, cfg: WorkerConfig) {
    let mut supervisor = SshxSupervisor::new(client, cfg);
    loop {
        match rx.recv_timeout(Duration::from_millis(20)) {
            Ok(SshxMessage::Record(record)) => supervisor.handle_record(&record),
            Err(mpsc::RecvTimeoutError::Timeout) => {}
            Err(mpsc::RecvTimeoutError::Disconnected) => break,
        }
        supervisor.drain_install_events();
        supervisor.poll_session();
    }
}

fn dispatch_record(
    table: &str,
    record: &Value,
    worker_tx: &mpsc::Sender<WorkerMessage>,
    sshx_tx: &mpsc::Sender<SshxMessage>,
) {
    if table == SSHX_TABLE {
        let _ = sshx_tx.send(SshxMessage::Record(record.clone()));
    } else {
        let _ = worker_tx.send(WorkerMessage::Record(record.clone()));
    }
}

/// The row is created on a client's first request too, but a device that has
/// never been asked keeps no row at all; bootstrap one so a request is always a
/// write into an existing row instead of a race against an insert.
fn initialize_sshx_row(client: &Client, cfg: &SupabaseConfig) {
    match fetch_sshx_row(client, cfg) {
        Ok(Some(_)) => {}
        Ok(None) => {
            if let Err(e) = create_sshx_row(client, cfg) {
                eprintln!("watchdog: sshx row bootstrap failed: {e}");
            }
        }
        Err(e) => eprintln!("watchdog: sshx row fetch failed: {e}"),
    }
}

fn main() -> Result<()> {
    let cfg = load_worker_config()?;
    let client = Client::builder()
        .timeout(Duration::from_secs(30))
        .build()
        .context("failed to build http client")?;
    initialize_sshx_row(&client, &cfg.supabase);
    run_realtime_loop(cfg)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg() -> SupabaseConfig {
        SupabaseConfig {
            url: "https://example.supabase.co".to_string(),
            key: "test-key".to_string(),
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
        }
    }

    #[test]
    fn watchdog_table_url_targets_device_row() {
        let url = watchdog_row_url(&cfg()).expect("url");
        assert_eq!(url.as_str(), "https://example.supabase.co/rest/v1/remote_device_commands?device_id=eq.AA%3ABB%3ACC%3ADD%3AEE%3AFF");
    }

    #[test]
    fn watchdog_completion_url_requires_command_and_running_tokens() {
        let url = watchdog_completion_row_url(&cfg(), "cmd-token-1").expect("url");
        assert_eq!(
            url.as_str(),
            "https://example.supabase.co/rest/v1/remote_device_commands?device_id=eq.AA%3ABB%3ACC%3ADD%3AEE%3AFF&running_command_token=eq.cmd-token-1&command_token=eq.cmd-token-1"
        );
    }

    #[test]
    fn watchdog_source_loopback_is_filtered() {
        assert!(should_filter_watchdog_echo(
            "dartsnut_watchdog:AA:BB:CC:DD:EE:FF",
            "AA:BB:CC:DD:EE:FF"
        ));
        assert!(!should_filter_watchdog_echo(
            "mobile_app",
            "AA:BB:CC:DD:EE:FF"
        ));
    }

    #[test]
    fn watchdog_completion_patch_shape_stores_file_url() {
        let patch = watchdog_completion_patch(
            "AA:BB:CC:DD:EE:FF",
            "cmd-token-1",
            0,
            "https://oss.example.com/device.log.gz",
        );
        assert_eq!(
            patch,
            json!({
                "command": "",
                "running_command_token": "",
                "started_at": Value::Null,
                "stop_requested_at": Value::Null,
                "status_code": 0,
                "log_filename": "https://oss.example.com/device.log.gz",
                "last_update_source": "dartsnut_watchdog:AA:BB:CC:DD:EE:FF"
            })
        );
    }
    #[test]
    fn abandoned_claim_patch_preserves_newer_command() {
        let patch = watchdog_abandoned_claim_patch(
            "AA:BB:CC:DD:EE:FF",
            STOPPED_STATUS_CODE,
            "old-command.tar.gz",
            false,
        );
        assert_eq!(
            patch,
            json!({
                "running_command_token": "",
                "started_at": Value::Null,
                "stop_requested_at": Value::Null,
                "status_code": STOPPED_STATUS_CODE,
                "log_filename": "old-command.tar.gz",
                "last_update_source": "dartsnut_watchdog:AA:BB:CC:DD:EE:FF"
            })
        );
        assert!(patch.get("command").is_none());
    }
    #[test]
    fn abandoned_claim_patch_clears_command_without_newer_command() {
        let patch = watchdog_abandoned_claim_patch(
            "AA:BB:CC:DD:EE:FF",
            STOPPED_STATUS_CODE,
            "old-command.tar.gz",
            true,
        );
        assert_eq!(patch.get("command"), Some(&json!("")));
    }

    #[test]
    fn watchdog_claim_patch_marks_running_token() {
        let patch =
            watchdog_claim_patch("AA:BB:CC:DD:EE:FF", "cmd-token-1", "2026-07-08T01:02:03Z");
        assert_eq!(
            patch,
            json!({
                "running_command_token": "cmd-token-1",
                "command_token": "cmd-token-1",
                "started_at": "2026-07-08T01:02:03Z",
                "stop_requested_at": Value::Null,
                "last_update_source": "dartsnut_watchdog:AA:BB:CC:DD:EE:FF"
            })
        );
    }

    #[test]
    fn watchdog_task_requires_non_empty_payload_and_uses_token() {
        let record = json!({
            "device_id": "AA:BB:CC:DD:EE:FF",
            "command": "  ls  ",
            "command_token": "cmd-token-1",
            "updated_at": "2026-07-02T00:00:00Z"
        });
        let request = build_watchdog_task(&record).expect("request");
        assert_eq!(request.command, "ls");
        assert_eq!(request.command_token, "cmd-token-1");
        assert_eq!(request.command_id, "AA:BB:CC:DD:EE:FF:cmd-token-1");
        assert!(build_watchdog_task(&json!({"command": "   "})).is_none());
    }

    #[test]
    fn watchdog_task_uses_updated_at_fallback_token_for_legacy_rows() {
        let record = json!({
            "device_id": "AA:BB:CC:DD:EE:FF",
            "command": "printf legacy",
            "command_token": "",
            "updated_at": "2026-07-02T00:00:00Z"
        });
        let request = build_watchdog_task(&record).expect("request");
        assert_eq!(request.command_token, "2026-07-02T00:00:00Z");
    }

    #[test]
    fn watchdog_task_skips_already_claimed_rows() {
        let record = json!({
            "device_id": "AA:BB:CC:DD:EE:FF",
            "command": "printf old",
            "command_token": "cmd-token-1",
            "running_command_token": "cmd-token-1",
            "updated_at": "2026-07-02T00:00:00Z"
        });
        assert!(build_watchdog_task(&record).is_none());
    }

    #[test]
    fn claimed_watchdog_task_can_be_cleared_without_rerun() {
        let record = json!({
            "device_id": "AA:BB:CC:DD:EE:FF",
            "command": "printf old",
            "command_token": "cmd-token-1",
            "running_command_token": "cmd-token-1",
            "updated_at": "2026-07-02T00:00:00Z"
        });
        let request = build_claimed_watchdog_task(&record).expect("request");
        assert_eq!(request.command, "printf old");
        assert_eq!(request.command_token, "cmd-token-1");
        assert_eq!(request.command_id, "AA:BB:CC:DD:EE:FF:cmd-token-1");
    }

    #[test]
    fn stop_request_applies_only_after_started_at() {
        let record = json!({
            "device_id": "AA:BB:CC:DD:EE:FF",
            "stop_requested_at": "2026-07-08T01:02:04Z"
        });
        assert!(record_requests_stop(&record, "2026-07-08T01:02:03Z"));
        assert!(!record_requests_stop(&record, "2026-07-08T01:02:05Z"));
    }

    #[test]
    fn stoppable_task_kills_process_group_and_returns_130() {
        let tmp = env::temp_dir();
        let (tx, rx) = std::sync::mpsc::channel();
        let handle =
            thread::spawn(move || execute_task_until_stopped("sleep 5", &tmp, &rx).expect("run"));
        thread::sleep(Duration::from_millis(100));
        tx.send(TaskInterrupt::Stop).expect("stop");
        let result = handle.join().expect("join");
        assert_eq!(result.status_code, STOPPED_STATUS_CODE);
        assert!(result.stopped);
    }

    #[test]
    fn prepare_shell_task_strips_sudo_when_root() {
        let prepared = prepare_shell_task("sudo systemctl restart dartsnut_python.service", 0);
        assert!(prepared.contains("sudo() { command \"$@\"; }"));
        assert!(prepared.contains("sudo systemctl restart dartsnut_python.service"));
    }

    #[test]
    fn prepare_shell_task_uses_noninteractive_sudo_when_not_root() {
        let prepared = prepare_shell_task("sudo systemctl status dartsnut_python.service", 1000);
        assert!(prepared.contains("sudo() { command sudo -n \"$@\"; }"));
        assert!(prepared.contains("sudo systemctl status dartsnut_python.service"));
    }

    #[test]
    fn successful_task_captures_stdout() {
        let tmp = env::temp_dir();
        let (_tx, rx) = std::sync::mpsc::channel();
        let result = execute_task_until_stopped("printf hello", &tmp, &rx).expect("run");
        assert_eq!(result.status_code, 0);
        assert_eq!(result.stdout, "hello");
        assert_eq!(result.stderr, "");
        assert!(!result.stopped);
    }

    #[test]
    fn failed_task_captures_stderr_and_status() {
        let tmp = env::temp_dir();
        let (_tx, rx) = std::sync::mpsc::channel();
        let result = execute_task_until_stopped("printf nope >&2; exit 7", &tmp, &rx).expect("run");
        assert_eq!(result.status_code, 7);
        assert_eq!(result.stdout, "");
        assert_eq!(result.stderr, "nope");
        assert!(!result.stopped);
    }

    #[test]
    fn tarball_contains_watchdog_log() {
        let unique = format!(
            "dartsnut-watchdog-test-{}",
            Utc::now().timestamp_nanos_opt().unwrap_or_default()
        );
        let dir = env::temp_dir().join(unique);
        let result = WatchdogResult {
            command: "printf hello".to_string(),
            status_code: 0,
            stdout: "hello".to_string(),
            stderr: String::new(),
            stopped: false,
            started_at: "2026-07-02T00:00:00Z".to_string(),
            finished_at: "2026-07-02T00:00:01Z".to_string(),
        };
        let archive =
            write_log_archive(&result, &dir, "cmd-1", "AA:BB:CC:DD:EE:FF").expect("archive");
        let file = File::open(&archive.path).expect("open archive");
        let dec = flate2::read::GzDecoder::new(file);
        let mut tar = tar::Archive::new(dec);
        let mut entries = tar.entries().expect("entries");
        let mut entry = entries.next().expect("one entry").expect("entry");
        assert_eq!(
            entry.path().expect("path").to_string_lossy(),
            archive.log_name
        );
        let mut content = String::new();
        entry.read_to_string(&mut content).expect("read");
        assert!(content.contains("printf hello"));
        assert!(content.contains("\"status_code\": 0"));
        assert!(content.contains("--- stdout ---"));
        assert!(content.contains("hello"));
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn upload_response_parses_file_url() {
        let file_url = parse_upload_file_url(
            r#"{"code":1001,"data":{"file_url":"https://oss.example.com/device.log.gz"}}"#,
        )
        .expect("parse");
        assert_eq!(file_url, "https://oss.example.com/device.log.gz");
    }

    #[test]
    fn log_id_strips_tar_gz_suffix() {
        assert_eq!(
            log_id_for_archive(Path::new("PD-123-cmd-1.tar.gz")),
            "PD-123-cmd-1"
        );
    }

    fn sshx_row(state: &str, token: &str, link: &str, expires_at: &str) -> SshxRow {
        SshxRow {
            device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            request_token: token.to_string(),
            state: state.to_string(),
            link: link.to_string(),
            started_at: "2026-10-21T01:00:00Z".to_string(),
            expires_at: expires_at.to_string(),
            stop_requested_at: String::new(),
        }
    }

    #[test]
    fn sshx_request_accepted_only_for_unhandled_requested_token() {
        let requested = sshx_row("requested", "tok-1", "", "");
        assert!(sshx_should_accept_request(&requested, ""));
        assert!(!sshx_should_accept_request(&requested, "tok-1"));
        assert!(!sshx_should_accept_request(&sshx_row("idle", "tok-1", "", ""), ""));
        assert!(!sshx_should_accept_request(&sshx_row("expired", "tok-1", "", ""), ""));
        assert!(!sshx_should_accept_request(&sshx_row("requested", "", "", ""), ""));
    }

    #[test]
    fn sshx_stop_only_applies_after_its_own_session_started() {
        let mut row = sshx_row("running", "tok-1", "https://sshx.io/s/x#y", "");
        row.stop_requested_at = "2026-10-21T01:02:00Z".to_string();
        assert!(sshx_stop_applies(&row, "2026-10-21T01:01:00Z"));
        assert!(!sshx_stop_applies(&row, "2026-10-21T01:03:00Z"));
        row.stop_requested_at = String::new();
        assert!(!sshx_stop_applies(&row, "2026-10-21T01:01:00Z"));
    }

    #[test]
    fn sshx_link_republish_only_when_row_lacks_same_link_and_expiry() {
        let link = "https://sshx.io/s/x#y";
        let running = sshx_row("running", "tok-1", link, "2026-10-21T01:05:00+00:00");
        assert!(sshx_link_already_published(
            &running,
            link,
            "2026-10-21T01:05:00Z"
        ));
        assert!(!sshx_link_already_published(
            &running,
            link,
            "2026-10-21T01:06:00Z"
        ));
        assert!(!sshx_link_already_published(&running, "https://sshx.io/s/z#y", "2026-10-21T01:05:00Z"));
        let idle = sshx_row("idle", "tok-1", link, "2026-10-21T01:05:00Z");
        assert!(!sshx_link_already_published(&idle, link, "2026-10-21T01:05:00Z"));
    }

    fn stub_bin() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/sshx_stub.sh")
    }

    #[test]
    fn sshx_session_publishes_link_from_stdout() {
        let pid_file = env::temp_dir().join(format!(
            "dartsnut-sshx-test-{}.pid",
            Utc::now().timestamp_nanos_opt().unwrap_or_default()
        ));
        let mut session = spawn_sshx_session(&stub_bin(), &pid_file).expect("spawn");
        assert_eq!(read_sshx_pid_file(&pid_file), Some(session.pgid));
        let deadline = Instant::now() + Duration::from_secs(30);
        let link = loop {
            if let Some(link) = session.try_read_link() {
                break link;
            }
            if Instant::now() >= deadline {
                let pgid = session.pgid;
                kill_process_group(pgid);
                let _ = session.child.kill();
                panic!("stub never printed a link");
            }
            thread::sleep(Duration::from_millis(50));
        };
        assert_eq!(link, "https://sshx.io/s/TESTLINK#SECRET");
        terminate_sshx_session(session);
        assert!(!pid_file.exists());
    }

    #[test]
    fn sshx_session_expiry_kills_the_process_group() {
        let pid_file = env::temp_dir().join(format!(
            "dartsnut-sshx-test-expiry-{}.pid",
            Utc::now().timestamp_nanos_opt().unwrap_or_default()
        ));
        let mut session = spawn_sshx_session(&stub_bin(), &pid_file).expect("spawn");
        let pgid = session.pgid;
        let deadline = Instant::now() + Duration::from_secs(30);
        while session.try_read_link().is_none() {
            if Instant::now() >= deadline {
                let pgid = session.pgid;
                let _ = fs::remove_file(&session.pid_file);
                kill_process_group(pgid);
                let _ = session.child.kill();
                panic!("stub never printed a link");
            }
            thread::sleep(Duration::from_millis(50));
        }
        session.deadline = Instant::now();
        assert!(session.has_expired());
        terminate_sshx_session(session);
        thread::sleep(Duration::from_millis(200));
        assert_eq!(process_comm(pgid), None, "session group should be gone");
        assert!(!pid_file.exists());
    }

    #[test]
    fn sshx_reaper_never_signals_a_pid_file_whose_process_is_not_sshx() {
        let pid_file = env::temp_dir().join(format!(
            "dartsnut-sshx-test-reap-{}.pid",
            Utc::now().timestamp_nanos_opt().unwrap_or_default()
        ));
        // Our own pid is alive, but its comm is the test binary, not `sshx`.
        // The file is still reported as spent so the row can be expired, and
        // the process we are not allowed to kill must survive.
        let own_pid = std::process::id();
        write_sshx_pid_file(&pid_file, own_pid).expect("write pid file");
        assert_eq!(reap_stale_sshx(&pid_file), Some(own_pid));
        assert!(!pid_file.exists());
        let alive = unsafe { libc::kill(own_pid as libc::pid_t, 0) } == 0;
        assert!(alive, "reaper must never signal a non-sshx pid");
    }

    #[test]
    fn installer_stderr_summary_drops_progress_meter() {
        let raw = concat!(
            "  % Total    % Received % Xferd  Average Speed   Time\n",
            "\r  0 2616k    0     0    0     0      0      0 --:--:-- --:--:-- --:--:--     0\r\n",
            "\n\u{1b}[31mtar: /usr/local/bin/sshx: Cannot open: Permission denied\u{1b}[0m\n"
        );
        let summary = summarize_installer_stderr(raw).expect("summary");
        assert!(summary.contains("Permission denied"));
        assert!(!summary.contains("% Total"));
        assert!(!summary.contains('\u{1b}'));
        assert_eq!(summarize_installer_stderr("  \n \r\n"), None);
    }

    #[test]
    fn sshx_installed_requires_executable_file() {
        let dir = env::temp_dir().join(format!(
            "dartsnut-sshx-test-installed-{}",
            Utc::now().timestamp_nanos_opt().unwrap_or_default()
        ));
        fs::create_dir_all(&dir).expect("mkdir");
        let missing = dir.join("sshx");
        assert!(!sshx_installed(&missing));
        fs::write(&missing, b"not executable").expect("write");
        assert!(!sshx_installed(&missing));
        let mut perms = fs::metadata(&missing).expect("meta").permissions();
        std::os::unix::fs::PermissionsExt::set_mode(&mut perms, 0o755);
        fs::set_permissions(&missing, perms).expect("chmod");
        assert!(sshx_installed(&missing));
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn sshx_install_retries_until_binary_appears() {
        let dir = env::temp_dir().join(format!(
            "dartsnut-sshx-test-install-{}",
            Utc::now().timestamp_nanos_opt().unwrap_or_default()
        ));
        fs::create_dir_all(&dir).expect("mkdir");
        let bin = dir.join("sshx");
        // The installer's own exit status is meaningless; the binary is the
        // signal, so a script that "fails" but drops the file must still count.
        let script = format!(
            "printf '#!/bin/sh\\n' > {}; chmod +x {}; exit 3",
            bin.display(),
            bin.display()
        );
        let rx = spawn_sshx_install_thread(bin.clone(), script);
        let event = rx.recv_timeout(Duration::from_secs(10)).expect("event");
        match event {
            SshxInstallEvent::Installed => {}
            SshxInstallEvent::AttemptFailed { error, .. } => panic!("unexpected failure: {error}"),
        }
        assert!(sshx_installed(&bin));
        let _ = fs::remove_dir_all(dir);
    }

    /// A client request must be accepted even when the row still carries the
    /// watchdog's own `last_update_source`. Every terminal patch leaves that
    /// field set, so filtering the echo first stranded every request after the
    /// first session in `requested` forever.
    #[test]
    fn sshx_accepts_request_that_carries_the_watchdog_source() {
        use std::io::{Read, Write};
        use std::net::TcpListener;

        let dir = env::temp_dir().join(format!(
            "dartsnut-sshx-test-echo-{}",
            Utc::now().timestamp_nanos_opt().unwrap_or_default()
        ));
        fs::create_dir_all(&dir).expect("mkdir");
        let pid_file = dir.join("sshx.pid");
        let bin = stub_bin();

        let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
        let addr = listener.local_addr().expect("addr");
        let seen: std::sync::Arc<std::sync::Mutex<Vec<(String, String)>>> = Default::default();
        let recorder = seen.clone();
        let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        let stop_flag = stop.clone();
        // A single connection serves every request: the client keeps it alive.
        let server = thread::spawn(move || {
            let Ok((mut stream, _)) = listener.accept() else {
                return;
            };
            let _ = stream.set_read_timeout(Some(Duration::from_millis(200)));
            let mut buf = Vec::new();
            let mut chunk = [0u8; 4096];
            while !stop_flag.load(std::sync::atomic::Ordering::SeqCst) {
                let n = match stream.read(&mut chunk) {
                    Ok(0) => break,
                    Ok(n) => n,
                    Err(_) => continue,
                };
                buf.extend_from_slice(&chunk[..n]);
                // Drain every complete request currently in the buffer.
                loop {
                    let text = String::from_utf8_lossy(&buf).to_string();
                    let Some(head_end) = text.find("\r\n\r\n") else {
                        break;
                    };
                    let len = text
                        .lines()
                        .find_map(|l| {
                            l.to_ascii_lowercase()
                                .strip_prefix("content-length:")
                                .map(|v| v.trim().parse::<usize>().unwrap_or(0))
                        })
                        .unwrap_or(0);
                    if buf.len() < head_end + 4 + len {
                        break;
                    }
                    let line = text.lines().next().unwrap_or("").to_string();
                    let body = text[head_end + 4..head_end + 4 + len].to_string();
                    recorder.lock().expect("lock").push((line, body));
                    buf.drain(..head_end + 4 + len);
                    let _ = stream.write_all(b"HTTP/1.1 204 No Content\r\n\r\n");
                }
            }
        });

        let cfg = WorkerConfig {
            supabase: SupabaseConfig {
                url: format!("http://{addr}"),
                key: "test-key".to_string(),
                device_id: "AA:BB:CC:DD:EE:FF".to_string(),
            },
            upload_url: String::new(),
            log_dir: dir.clone(),
            repo_root: dir.clone(),
        };
        let mut supervisor = SshxSupervisor {
            client: Client::new(),
            cfg,
            session: None,
            install_rx: None,
            last_row: SshxRow::default(),
            handled_request_token: String::new(),
            handled_running_token: String::new(),
        };

        let record = json!({
            "device_id": "AA:BB:CC:DD:EE:FF",
            "state": "requested",
            "request_token": "tok-after-session",
            "link": "",
            "status_code": Value::Null,
            "requested_at": Value::Null,
            "started_at": Value::Null,
            "expires_at": Value::Null,
            "ended_at": Value::Null,
            "stop_requested_at": Value::Null,
            "last_update_source": "dartsnut_watchdog:AA:BB:CC:DD:EE:FF",
        });
        // The stub binary exists, so acceptance spawns a session as well as
        // patching; the pid file is redirected into the temp dir. The repo
        // reads both paths from the environment, so the override is scoped
        // through a guard -- a failed assertion must not leak it into the
        // tests that run after this one in the same process.
        struct EnvGuard(&'static str);
        impl Drop for EnvGuard {
            fn drop(&mut self) {
                env::remove_var(self.0);
            }
        }
        env::set_var("DARTSNUT_SSHX_BIN", &bin);
        let _bin_guard = EnvGuard("DARTSNUT_SSHX_BIN");
        env::set_var("DARTSNUT_SSHX_PID_FILE", &pid_file);
        let _pid_guard = EnvGuard("DARTSNUT_SSHX_PID_FILE");
        supervisor.handle_record(&record);

        assert_eq!(supervisor.handled_request_token, "tok-after-session");
        let deadline = Instant::now() + Duration::from_secs(10);
        let bodies = loop {
            let mine: Vec<String> = seen
                .lock()
                .expect("lock")
                .iter()
                .filter(|(line, _)| line.starts_with("PATCH "))
                .map(|(_, body)| body.clone())
                .collect();
            if !mine.is_empty() {
                break mine;
            }
            if Instant::now() >= deadline {
                panic!("watchdog never patched the row: request was treated as an echo");
            }
            thread::sleep(Duration::from_millis(50));
        };
        assert!(
            bodies.iter().any(|b| b.contains("\"state\":\"installing\"")),
            "accept patch should claim the request: {bodies:?}"
        );
        if let Some(session) = supervisor.session.take() {
            terminate_sshx_session(session);
        }
        stop.store(true, std::sync::atomic::Ordering::SeqCst);
        let _ = server.join();
        let _ = fs::remove_dir_all(dir);
    }
}
