{
  mkFeatureModule,
  pkgs,
  lib,
  ...
}@args:
mkFeatureModule {
  path = [
    "desktop"
    "media"
  ];
  description = "Media playback and creative tools";
  subFeatures = {
    mpv = {
      description = "MPV video player with custom bindings";
      default = true;
    };
    music = {
      description = "Music streaming (Spotify, ncspot)";
      default = false;
    };
    anime = {
      description = "Anime tools (ani-cli, trackma)";
      default = false;
    };
    graphics = {
      description = "Image viewers and editors (imv, gimp)";
      default = true;
    };
    documents = {
      description = "Document viewers (zathura, ebook tools)";
      default = true;
    };
    recording = {
      description = "Screen recording and media tools (ffmpeg, yt-dlp)";
      default = true;
    };
  };
  dotfiles.configFile."mpv/scripts/video-projection" = "mpv/scripts/video-projection";
  configFn =
    {
      config,
      lib,
      pkgs,
      cfg,
      user,
      helpers,
      ...
    }:
    let
      capturePaths = config.sinnix.paths.capturePaths;
      mpvSocket = "/run/user/${toString config.users.users.${user}.uid}/mpv.sock";
      scriptPkgs = helpers.mkSinnixPackagesFor pkgs;
    in
    lib.mkMerge [
      # MPV video player
      (lib.mkIf cfg.mpv.enable {
        home-manager.users.${user} =
          {
            pkgs,
            lib,
            config,
            ...
          }:
          {
            home.sessionVariables = {
              MPV_SCREENSHOT_DIR = "${capturePaths.screenshot}/mpv";
              MPVC_SOCKET = mpvSocket;
            };

            home.packages = with pkgs; [
              mpvc
              svp
              scriptPkgs.video-projection
            ];

            programs.mpv = {
              enable = true;
              # The global gaming overlay adds roughly half a second to
              # Vulkan teardown even while hidden. Keep it out of MPV only.
              extraMakeWrapperArgs = [
                "--unset"
                "MANGOHUD"
              ];
              config = {
                input-default-bindings = "no";
                profile = "normal";
                # mpv.desktop enables pseudo-gui, whose default is to stay
                # open at EOF. Still allow an empty window for drag and drop.
                idle = "once";
                fs = true;
                force-window = "yes";
                # Local control follows the newest player; the runtime directory is private.
                input-ipc-server = mpvSocket;
                vo = "gpu-next";
                hwdec = "auto-safe";
                video-sync = "display-resample";
                drm-vrr-enabled = "no";
                wayland-content-type = "none";
                audio-file-auto = "fuzzy";
                audio-pitch-correction = true;
                alang = "jp,jpn,en,eng,pl,pol";
                slang = "en,eng,pl,pol,jp,jpn";
                osd-level = 1;
                osd-duration = 2000;
                screenshot-format = "png";
                screenshot-png-compression = 9;
                screenshot-template = "${capturePaths.screenshot}/mpv/%F-%P-%n";
                save-position-on-quit = true;
                resume-playback = "yes";
                hdr-compute-peak = false;
                sub-auto = "fuzzy";
                sub-file-paths = "sub:subs:subtitles";
                sub-font-size = 50;
              };

              profiles = {
                # Audio-only playback keeps its window (controls still work)
                # but never fullscreens — a fullscreen black window over an
                # HDR desktop was the "screen blanked" complaint.
                audio-only = {
                  profile-cond = ''p["current-tracks/video"] == nil or p["current-tracks/video/image"] == true'';
                  profile-restore = "copy";
                  fs = "no";
                };
                normal = {
                  ytdl-format = "bestvideo[height<=?1440]+bestaudio/best";
                  hr-seek-framedrop = "no";
                  scale = "ewa_lanczossharp";
                  cscale = "spline36";
                  dscale = "mitchell";
                  dither-depth = "auto";
                  correct-downscaling = "yes";
                  sigmoid-upscaling = "yes";
                  deband = "yes";
                };
                bench = {
                  audio = "no";
                  untimed = "yes";
                  video-sync = "display-desync";
                  opengl-swapinterval = "0";
                };
              };

              bindings = {
                "MBTN_LEFT" = "ignore";
                "MBTN_LEFT_DBL" = "cycle fullscreen";
                "MBTN_RIGHT" = "cycle pause";
                "WHEEL_UP" = "seek 10";
                "WHEEL_DOWN" = "seek -10";
                "l" = "seek 1 keyframes";
                "h" = "seek -1 keyframes";
                "Shift+l" = "no-osd seek 10 keyframes";
                "Shift+h" = "no-osd seek -10 keyframes";
                "ctrl+l" = "frame-step";
                "ctrl+h" = "frame-back-step";
                "alt+l" = "frame-step";
                "alt+h" = "frame-back-step";
                "j" = "add chapter 1";
                "k" = "add chapter -1";
                "shift+j" = "playlist-next";
                "shift+k" = "playlist-prev";
                "SPACE" = "cycle pause";
                "m" = "cycle mute";
                "f" = "cycle fullscreen";
                "ESC" = "set fullscreen no";
                "o" = "ab-loop";
                "i" = "script-binding stats/display-stats-toggle";
                "p" = "script-message osc-visibility auto";
                "P" = "script-message osc-visibility always";
                "v" = "vf toggle @fps_anime ; vf toggle @fps_film";
                "V" = "vf set \"\"";
                "q" = "quit";
                "Q" = "quit-watch-later";
                "ctrl+c" = "quit";
                "s" = "cycle sub";
                "S" = "cycle sub down";
                "a" = "cycle audio";
                "A" = "cycle audio down";
                "[" = "multiply speed 0.9091";
                "]" = "multiply speed 1.1";
                "{" = "multiply speed 0.5";
                "}" = "multiply speed 2.0";
                "BS" = "set speed 1.0";
                "alt+-" = "add sub-delay -0.1";
                "alt++" = "add sub-delay 0.1";
                "ctrl++" = "add audio-delay 0.100";
                "ctrl+-" = "add audio-delay -0.100";
                "z" = "add video-zoom 0.1";
                "Z" = "add video-zoom -0.1";
                "alt+BS" = "set video-zoom 0 ; set video-pan-x 0 ; set video-pan-y 0";
              };
            };
          };
      })

      # Music streaming
      (lib.mkIf cfg.music.enable {
        home-manager.users.${user}.home.packages = with pkgs; [
          spotify
          ncspot
        ];
      })

      # Anime tools
      (lib.mkIf cfg.anime.enable {
        home-manager.users.${user}.home.packages = with pkgs; [
          ani-cli
          trackma
        ];
      })

      # Graphics tools
      (lib.mkIf cfg.graphics.enable {
        home-manager.users.${user} =
          { pkgs, lib, ... }:
          {
            home.packages = with pkgs; [
              imv
              gimp
            ];

            xdg.desktopEntries.imv = {
              name = "imv";
              genericName = "Image Viewer";
              comment = "Lightweight image viewer (nixpkgs' meson build already enables libheif/libjxl/libwebp)";
              exec = "imv %F";
              categories = [
                "Graphics"
                "Viewer"
                "Photography"
              ];
              mimeType = [
                "image/jpeg"
                "image/png"
                "image/gif"
                "image/webp"
                "image/avif"
                "image/heif"
                "image/heic"
                "image/jxl"
                "image/tiff"
                "image/bmp"
              ];
            };
          };
      })

      # Document viewers
      (lib.mkIf cfg.documents.enable {
        home-manager.users.${user}.home.packages = with pkgs; [
          zathura
          epy
          tdf
          fanficfare
        ];
      })

      # Recording and media tools
      (lib.mkIf cfg.recording.enable {
        # KMS capture needs the system wrapper so interactive recordings do
        # not fall back to a polkit/root-authentication round trip. The
        # command-line full-quality profile lives in scripts/screen-record;
        # GTK remains available for ad-hoc recordings with lighter settings.
        programs.gpu-screen-recorder.enable = true;

        home-manager.users.${user}.home.packages = with pkgs; [
          gpu-screen-recorder
          gpu-screen-recorder-gtk
          ffmpeg
          yt-dlp
          scriptPkgs.screen-record
          # Clipboard->yt-dlp watcher. It must drain wl-paste's pipe; a
          # `wl-paste -w sh -c '...'` one-liner that leaves it undrained
          # freezes single-instance kitty.
          scriptPkgs.ytdlp-clip-watch
        ];
      })
    ];
} args
