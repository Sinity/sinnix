//! The signed-in ChatGPT login of the normal client, read once and never written.
//!
//! Loading a login only reads its store. Refreshing one is the work of upstream's login
//! manager, which this program never creates: an expired login stays as it is until the
//! normal client has renewed it. The checks follow upstream's own connection to Codex Cloud
//! (`app-server-client/src/cloud_backend/auth.rs`), and settings that this program could not
//! apply are a reason to stop.

use crate::Stop;
use codex_cloud_client::Client;
use codex_cloud_client::Credentials;
use codex_config::ConfigLayerStack;
use codex_config::LoaderOverrides;
use codex_config::NoopThreadConfigLoader;
use codex_config::config_toml::ConfigToml;
use codex_config::loader::load_config_layers_state;
use codex_config::types::AuthKeyringBackendKind;
use codex_features::Feature;
use codex_features::FeatureConfigSource;
use codex_features::FeatureOverrides;
use codex_features::Features;
use codex_file_system as files;
use codex_http_client::HttpClientFactory;
use codex_http_client::OutboundProxyPolicy;
use codex_login::AuthConfig;
use codex_login::AuthRouteConfig;
use codex_login::token_data::parse_jwt_expiration;
use codex_protocol::account::PlanType;
use codex_protocol::auth::AuthMode;
use codex_utils_absolute_path::AbsolutePathBufGuard;
use codex_utils_path_uri::PathUri;
use std::io;
use std::path::Path;
use std::time::SystemTime;

type Sandbox<'a> = Option<&'a files::FileSystemSandboxContext>;
type Reply<'a, T> = files::ExecutorFileSystemFuture<'a, T>;

fn stop(reason: &'static str) -> Stop {
    Stop::Reader(reason, None)
}

/// A client for the two history reads, with the login the normal client uses.
pub(crate) async fn client(origin: &str, overrides: LoaderOverrides) -> Result<Client, Stop> {
    if codex_login::is_workload_identity_selected() {
        return Err(stop("unsupported_login"));
    }
    let home = codex_utils_home_dir::find_codex_home().map_err(|_| stop("no_configuration"))?;
    let (factory, credentials) = credentials(home.as_path(), overrides).await?;
    Client::new(&factory, origin, credentials).map_err(Stop::from)
}

async fn credentials(
    home: &Path,
    overrides: LoaderOverrides,
) -> Result<(HttpClientFactory, Credentials), Stop> {
    let layers = load_config_layers_state(
        &ReadOnly,
        home,
        /*cwd*/ None,
        /*cli_overrides*/ &[],
        overrides,
        &NoopThreadConfigLoader,
    )
    .await
    .map_err(|_| stop("no_configuration"))?;
    let (config, factory) = settings(home, &layers)?;
    // Only a login that is complete in its store: other kinds ask a server while they load.
    let auth = config
        .load_auth_with_modes(
            /*enable_codex_api_key_env*/ false,
            Some(&[AuthMode::Chatgpt, AuthMode::ChatgptAuthTokens]),
        )
        .await
        .map_err(|_| stop("no_login"))?
        .ok_or_else(|| stop("no_login"))?;
    if !auth.is_chatgpt_auth() || auth.is_fedramp_account() {
        return Err(stop("unsupported_login"));
    }
    if !auth.account_plan_type().is_some_and(plan_has_no_policy) {
        return Err(stop("managed_settings"));
    }
    let account = auth
        .get_account_id()
        .ok_or_else(|| stop("unsupported_login"))?;
    let token = auth.get_token().map_err(|_| stop("no_login"))?;
    if let Ok(Some(expires)) = parse_jwt_expiration(&token)
        && SystemTime::from(expires) <= SystemTime::now()
    {
        return Err(stop("login_expired"));
    }
    Ok((
        factory,
        Credentials::new(&token, &account).map_err(Stop::from)?,
    ))
}

/// Upstream asks the account's server for managed settings unless the plan is known to have
/// none (`cloud-config/src/chatgpt.rs`). This program does not ask, so it takes only those.
fn plan_has_no_policy(plan: PlanType) -> bool {
    use PlanType::*;
    matches!(plan, Free | Go | Plus | Pro | ProLite | ProMax) || plan.is_team_like()
}

/// What `core/src/config/auth_keyring.rs` derives from the same layers.
fn settings(
    home: &Path,
    layers: &ConfigLayerStack,
) -> Result<(AuthConfig, HttpClientFactory), Stop> {
    // Upstream does not connect under managed settings that Cloud cannot enforce.
    let mut managed = layers.requirements_toml().clone();
    managed.allowed_sandbox_modes = None;
    managed.allowed_web_search_modes = None;
    managed.computer_use = None;
    managed.windows = None;
    managed.workload_grants = None;
    managed.allowed_login_methods = None;
    managed.allowed_chatgpt_workspaces = None;
    managed.cli_auth_credentials_store = None;
    managed.clear_network();
    if !managed.is_empty() {
        return Err(stop("managed_settings"));
    }

    let config: ConfigToml = {
        let _relative_to = AbsolutePathBufGuard::new(home);
        ConfigToml::try_from(layers.effective_config()).map_err(|_| stop("no_configuration"))?
    };
    // The packaged defaults are the lowest layer and hold the production address.
    let default_url = layers
        .layers_low_to_high()
        .next()
        .and_then(|layer| layer.config.get("chatgpt_base_url")?.as_str());
    if config.chatgpt_base_url.as_deref() != default_url {
        return Err(stop("other_backend"));
    }

    let features = Features::from_sources(
        FeatureConfigSource {
            features: config.features.as_ref(),
            experimental_use_unified_exec_tool: config.experimental_use_unified_exec_tool,
        },
        FeatureConfigSource::default(),
        FeatureOverrides::default(),
    );
    let factory = if features.enabled(Feature::RespectSystemProxy) {
        HttpClientFactory::new(OutboundProxyPolicy::RespectSystemProxy)
    } else if features.enabled(Feature::SystemProxyFallback) {
        HttpClientFactory::new(OutboundProxyPolicy::ReqwestDefault).with_system_proxy_fallback()
    } else {
        HttpClientFactory::new(OutboundProxyPolicy::ReqwestDefault)
    };
    let requirements = layers.requirements();
    let workspaces: Option<Vec<String>> = config.forced_chatgpt_workspace_id.map(|workspaces| {
        workspaces
            .into_vec()
            .iter()
            .map(|workspace| workspace.trim().to_owned())
            .filter(|workspace| !workspace.is_empty())
            .collect()
    });
    let auth = AuthConfig {
        codex_home: home.to_path_buf(),
        auth_credentials_store_mode: match &requirements.cli_auth_credentials_store {
            Some(required) => required.value,
            None => config.cli_auth_credentials_store.unwrap_or_default(),
        },
        keyring_backend_kind: if features.enabled(Feature::SecretAuthStorage) {
            AuthKeyringBackendKind::Secrets
        } else {
            AuthKeyringBackendKind::Direct
        },
        forced_login_method: config.forced_login_method,
        chatgpt_base_url: None,
        // An empty old-style setting means no restriction.
        forced_chatgpt_workspace_id: workspaces.filter(|workspaces| !workspaces.is_empty()),
        managed_auth_policy: requirements.managed_auth_policy(),
        auth_route_config: AuthRouteConfig::from_http_client_factory(factory.clone()),
    };
    auth.validate().map_err(|_| stop("unsupported_login"))?;
    Ok((auth, factory))
}

/// The file access that upstream's configuration loader is given: it cannot write through it.
struct ReadOnly;

fn refused<'a, T: 'a>() -> Reply<'a, T> {
    Box::pin(async { Err(io::ErrorKind::ReadOnlyFilesystem.into()) })
}

impl files::ExecutorFileSystem for ReadOnly {
    fn canonicalize<'a>(&'a self, path: &'a PathUri, _: Sandbox<'a>) -> Reply<'a, PathUri> {
        Box::pin(async move {
            let path = path.to_abs_path()?.canonicalize()?;
            Ok(PathUri::from_abs_path(&path))
        })
    }

    fn read_file<'a>(
        &'a self,
        path: &'a PathUri,
        _: files::ReadFileOptions,
        _: Sandbox<'a>,
    ) -> Reply<'a, Vec<u8>> {
        Box::pin(async move { tokio::fs::read(path.to_abs_path()?.as_path()).await })
    }

    fn get_metadata<'a>(
        &'a self,
        path: &'a PathUri,
        options: files::GetMetadataOptions,
        _: Sandbox<'a>,
    ) -> Reply<'a, files::FileMetadata> {
        Box::pin(async move {
            let path = path.to_abs_path()?;
            let found = if options.follow_symlinks {
                tokio::fs::metadata(path.as_path()).await?
            } else {
                tokio::fs::symlink_metadata(path.as_path()).await?
            };
            Ok(files::FileMetadata {
                is_directory: found.is_dir(),
                is_file: found.is_file(),
                is_symlink: found.is_symlink(),
                size: found.len(),
                created_at_ms: 0,
                modified_at_ms: 0,
            })
        })
    }

    fn read_file_stream<'a>(
        &'a self,
        _: &'a PathUri,
        _: Sandbox<'a>,
    ) -> Reply<'a, files::FileSystemReadStream> {
        refused()
    }

    fn write_file<'a>(
        &'a self,
        _: &'a PathUri,
        _: Vec<u8>,
        _: files::WriteFileOptions,
        _: Sandbox<'a>,
    ) -> Reply<'a, ()> {
        refused()
    }

    fn create_directory<'a>(
        &'a self,
        _: &'a PathUri,
        _: files::CreateDirectoryOptions,
        _: Sandbox<'a>,
    ) -> Reply<'a, ()> {
        refused()
    }

    fn read_directory<'a>(
        &'a self,
        _: &'a PathUri,
        _: Sandbox<'a>,
    ) -> Reply<'a, Vec<files::ReadDirectoryEntry>> {
        refused()
    }

    fn walk<'a>(
        &'a self,
        _: &'a PathUri,
        _: files::WalkOptions,
        _: Sandbox<'a>,
    ) -> Reply<'a, files::WalkOutcome> {
        refused()
    }

    fn remove<'a>(
        &'a self,
        _: &'a PathUri,
        _: files::RemoveOptions,
        _: Sandbox<'a>,
    ) -> Reply<'a, ()> {
        refused()
    }

    fn copy<'a>(
        &'a self,
        _: &'a PathUri,
        _: &'a PathUri,
        _: files::CopyOptions,
        _: Sandbox<'a>,
    ) -> Reply<'a, ()> {
        refused()
    }
}

#[cfg(test)]
#[path = "login_tests.rs"]
mod tests;
