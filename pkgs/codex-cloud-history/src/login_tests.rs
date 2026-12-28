//! Synthetic logins in a temporary home. Loading must leave every byte of it alone.
use super::*;
use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use pretty_assertions::assert_eq;
use serde_json::Value;
use serde_json::json;
use std::collections::BTreeMap;
use std::fs;
use std::path::PathBuf;

const WORKSPACE: &str = "workspace-1";
const TOMORROW: i64 = 86_400;

fn jwt(claims: Value) -> String {
    let part = |value: &Value| URL_SAFE_NO_PAD.encode(value.to_string());
    let header = part(&json!({"alg": "none", "typ": "JWT"}));
    format!(
        "{header}.{}.{}",
        part(&claims),
        URL_SAFE_NO_PAD.encode("signature")
    )
}

fn chatgpt(plan: &str, expires_in: i64) -> Value {
    let now = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    let account = json!({
        "chatgpt_plan_type": plan,
        "chatgpt_user_id": "user-1",
        "chatgpt_account_id": WORKSPACE,
    });
    json!({
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": null,
        "tokens": {
            "id_token": jwt(json!({"https://api.openai.com/auth": account})),
            "access_token": jwt(json!({"exp": now + expires_in})),
            "refresh_token": "synthetic-refresh-token",
            "account_id": WORKSPACE,
        },
        "last_refresh": "2026-01-05T10:00:00Z",
    })
}

/// Every file below a directory with its content and time of change.
fn everything(root: &Path) -> BTreeMap<PathBuf, (Vec<u8>, SystemTime)> {
    let mut found = BTreeMap::new();
    for entry in fs::read_dir(root).unwrap() {
        let path = entry.unwrap().path();
        let changed = path.metadata().unwrap().modified().unwrap();
        let mut content = Vec::new();
        if path.is_dir() {
            found.extend(everything(&path));
        } else {
            content = fs::read(&path).unwrap();
        }
        found.insert(path, (content, changed));
    }
    found
}

struct Host {
    login: Value,
    config: &'static str,
    requirements: &'static str,
}

impl Host {
    async fn open(self) -> Result<(), Stop> {
        let root = tempfile::tempdir().unwrap();
        let system = root.path().join("etc");
        let home = root.path().join("home");
        fs::create_dir(&system).unwrap();
        fs::create_dir(&home).unwrap();
        fs::write(home.join("auth.json"), self.login.to_string()).unwrap();
        fs::write(home.join("config.toml"), self.config).unwrap();
        fs::write(system.join("requirements.toml"), self.requirements).unwrap();
        let before = everything(root.path());
        let overrides = LoaderOverrides {
            managed_config_path: Some(system.join("managed_config.toml")),
            system_config_path: Some(system.join("config.toml")),
            system_requirements_path: Some(system.join("requirements.toml")),
            ..Default::default()
        };
        let opened = credentials(&home, overrides).await;
        assert_eq!(everything(root.path()), before);
        let (factory, credentials) = opened?;
        // Only built: nothing here sends a request.
        Client::new(&factory, crate::ORIGIN, credentials).map_err(Stop::from)?;
        Ok(())
    }
}

async fn open(login: Value, config: &'static str, requirements: &'static str) -> Result<(), Stop> {
    Host {
        login,
        config,
        requirements,
    }
    .open()
    .await
}

#[tokio::test]
async fn reads_a_personal_login_without_a_change() {
    for plan in ["plus", "pro", "team"] {
        assert_eq!(open(chatgpt(plan, TOMORROW), "", "").await, Ok(()));
    }
    let own = "model = \"example\"\ncli_auth_credentials_store = \"file\"\n\
               forced_chatgpt_workspace_id = \"workspace-1\"\n\
               [features]\nrespect_system_proxy = true\n";
    let managed = "allowed_sandbox_modes = [\"read-only\", \"workspace-write\"]\n\
                   allowed_chatgpt_workspaces = [\"workspace-1\"]\n";
    assert_eq!(open(chatgpt("pro", TOMORROW), own, managed).await, Ok(()));
}

#[tokio::test]
async fn an_expired_login_waits_for_the_normal_client() {
    assert_eq!(
        open(chatgpt("pro", -1), "", "").await,
        Err(stop("login_expired"))
    );
}

#[tokio::test]
async fn refuses_what_it_could_not_apply() {
    let key = json!({"auth_mode": "apikey", "OPENAI_API_KEY": "synthetic-key"});
    assert_eq!(open(key, "", "").await, Err(stop("no_login")));
    assert_eq!(
        open(json!({"tokens": 1}), "", "").await,
        Err(stop("no_login"))
    );
    // Such an account can have settings on a server that this program does not ask.
    for plan in ["business", "enterprise", "edu", "a-later-plan"] {
        assert_eq!(
            open(chatgpt(plan, TOMORROW), "", "").await,
            Err(stop("managed_settings"))
        );
    }
    for (config, requirements, reason) in [
        (
            "",
            "allowed_approval_policies = [\"never\"]\n",
            "managed_settings",
        ),
        (
            "",
            "[features]\nsecret_auth_storage = true\n",
            "managed_settings",
        ),
        (
            "",
            "allowed_chatgpt_workspaces = [\"workspace-2\"]\n",
            "no_login",
        ),
        (
            "forced_chatgpt_workspace_id = \"workspace-2\"\n",
            "",
            "no_login",
        ),
        ("forced_login_method = \"api\"\n", "", "no_login"),
        (
            "chatgpt_base_url = \"https://example.invalid/\"\n",
            "",
            "other_backend",
        ),
        ("this is no TOML", "", "no_configuration"),
    ] {
        assert_eq!(
            open(chatgpt("pro", TOMORROW), config, requirements).await,
            Err(stop(reason)),
            "{config}{requirements}"
        );
    }
}

#[tokio::test]
async fn upstream_cannot_write_through_the_file_access() {
    use codex_file_system::ExecutorFileSystem;
    let root = tempfile::tempdir().unwrap();
    let path = codex_utils_absolute_path::AbsolutePathBuf::from_absolute_path(
        root.path().join("config.toml"),
    )
    .unwrap();
    let path = PathUri::from_abs_path(&path);
    let written = ReadOnly
        .write_file(
            &path,
            b"x".to_vec(),
            Default::default(),
            /*sandbox*/ None,
        )
        .await;
    assert_eq!(
        written.unwrap_err().kind(),
        io::ErrorKind::ReadOnlyFilesystem
    );
    assert!(everything(root.path()).is_empty());
}
