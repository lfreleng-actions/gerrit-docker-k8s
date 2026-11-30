#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

# Prepare the Gerrit site on the persistent volume. A site with
# .chart/initialised, or an unfinished upgrade, first goes through
# site-upgrade.py, which compares the site's Gerrit release with the
# image's and, by siteUpgrade.mode, warns, refuses or upgrades, before
# the site's binaries or configuration change. Every start but one
# that upgraded, which installed them under the backup lock, then
# refreshes the binaries and enabled plugins from the image, replaces
# etc/gerrit.config, jgit.config, notedb.config, log4j.properties,
# replication.config, its/actions-its-jira.config, healthcheck.config,
# events-log.config and lfs.config with the files the chart rendered,
# applies the allowed keys of the operator's runtime overrides
# ConfigMap, when mounted, to etc/gerrit.config, puts the SAML profile
# chart.saml.profile names in place of its [saml] section, with its own
# keystore copied into etc/ when it has one, and installs the hooks and gerrit-to-platform configuration. A site
# without .chart/initialised also gets "gerrit init" on the rendered
# configuration, then that marker and .chart/backup-lock, the backup
# CronJob's sign that the site is ready. With GERRIT_SITE_PREPARE_ONLY
# set it skips the release check and stops after the binaries, jars
# and configuration, for site-import and the upgrade. The volume is
# mounted at GERRIT_SITE so the image's /var/gerrit stays visible.

set -eu

site=${GERRIT_SITE:?}
image_bin=${GERRIT_IMAGE_BIN:-/var/gerrit/bin}
config="$site/etc/gerrit.config"
rendered=${GERRIT_RENDERED_CONFIG:?}
catalogue=${GERRIT_CATALOGUE:-/var/gerrit-catalogue}
tools_bin=${GERRIT_TOOLS_BIN:-/opt/gerrit-tools/bin}
hook_scripts=${GERRIT_HOOK_SCRIPTS:-/hook-scripts}

# Create the directories the pod mounts by subPath before the kubelet
# does: it would create any missing one owned by root
# shellcheck disable=SC2086
(cd "$site" && mkdir -p bin plugins lib ${GERRIT_SITE_DIRS:-})

copy_jars() {
  kind=$1
  dest=$2
  shift 2
  for name in "$@"; do
    src="$catalogue/$kind/$name.jar"
    if [ ! -f "$src" ]; then
      echo "ERROR: $src is not in the image catalogue" >&2
      exit 1
    fi
    cp "$src" "$dest/"
  done
}

# The site's plugins and libraries are exactly the ones named: clear
# every entry, hidden ones too, since Gerrit loads a plugin named
# .jar, then copy each from the image catalogue. An absent catalogue
# is fine while nothing is named. The lists are space-separated jar
# names: split them, never glob.
install_binaries() {
  cp "$image_bin/gerrit.war" "$image_bin/gerrit.sh" "$site/bin/"
  find "$site/plugins" "$site/lib" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
  set -f
  # shellcheck disable=SC2086
  copy_jars plugins "$site/plugins" ${GERRIT_PLUGINS:-}
  # shellcheck disable=SC2086
  copy_jars lib "$site/lib" ${GERRIT_LIBS:-}
  set +f
}

# Print a key from a config file, or nothing when the key is absent.
# Any other failure, such as an unreadable or malformed file, stops
# the script: reading it as absent could discard the site's identity.
get_key() {
  if [ ! -r "$1" ]; then
    echo "ERROR: cannot read $1" >&2
    exit 1
  fi
  rc=0
  git config -f "$1" --get "$2" || rc=$?
  if [ "$rc" -gt 1 ]; then
    echo "ERROR: cannot read $2 from $1" >&2
    exit 1
  fi
}

# gerrit.serverId is site identity: Gerrit refuses changes stamped
# with another ID, so no render may change it. An empty value keeps
# the site's own ID.
want_id=$(get_key "$rendered/gerrit.config" gerrit.serverId)
site_id() {
  if [ -e "$config" ]; then
    get_key "$config" gerrit.serverId
  fi
}
have_id=$(site_id)
if [ -n "$want_id" ] && [ -n "$have_id" ] && [ "$want_id" != "$have_id" ]; then
  echo "ERROR: gerrit.serverId $want_id does not match the site's $have_id" >&2
  exit 1
fi

# Replace a chart-owned file without writing through what is there:
# an imported site may hold a relative symlink in its place, such as
# etc/events-log.config -> gerrit.config, which cp would follow
replace_file() {
  rm -f "$2"
  cp "$1" "$2"
}

install_config() {
  replace_file "$rendered/gerrit.config" "$config.new"
  if [ -z "$want_id" ] && [ -n "$have_id" ]; then
    git config -f "$config.new" gerrit.serverId "$have_id"
  fi
  mv -f "$config.new" "$config"
  for name in jgit.config notedb.config log4j.properties; do
    replace_file "$rendered/$name" "$site/etc/$name"
  done
  # Rendered only with replication enabled; the chart owns the file,
  # so a disabled render removes the site's copy
  if [ -e "$rendered/replication.config" ]; then
    replace_file "$rendered/replication.config" "$site/etc/replication.config"
  else
    rm -f "$site/etc/replication.config"
  fi
  # Rendered only with its-jira enabled, and owned by the chart in the
  # same way
  if [ -e "$rendered/actions-its-jira.config" ]; then
    mkdir -p "$site/etc/its"
    replace_file "$rendered/actions-its-jira.config" "$site/etc/its/actions-its-jira.config"
  else
    rm -f "$site/etc/its/actions-its-jira.config"
  fi
  # Rendered only with healthcheck enabled, and owned by the chart in
  # the same way
  if [ -e "$rendered/healthcheck.config" ]; then
    replace_file "$rendered/healthcheck.config" "$site/etc/healthcheck.config"
  else
    rm -f "$site/etc/healthcheck.config"
  fi
  # Rendered only with events-log enabled, and owned by the chart in
  # the same way, so an imported copy never points the plugin at
  # another site's store
  if [ -e "$rendered/events-log.config" ]; then
    replace_file "$rendered/events-log.config" "$site/etc/events-log.config"
  else
    rm -f "$site/etc/events-log.config"
  fi
  # Rendered only with lfs enabled, and owned by the chart in the same
  # way; render-config writes the keys to lfs.secure.config
  if [ -e "$rendered/lfs.config" ]; then
    replace_file "$rendered/lfs.config" "$site/etc/lfs.config"
  else
    rm -f "$site/etc/lfs.config"
  fi
}

# Keys an operator may set from the runtime overrides ConfigMap, the
# one place they are listed; extend it here, and in "Runtime
# overrides" in the chart README, for later features. Nothing
# chart-derived belongs here: auth.type, the http*Header keys, [saml],
# httpd.filterClass and gerrit.serverId stay as the render sets them.
# A chart.* key is a setting of one of the chart's own steps, which
# reads it from the ConfigMap; it never reaches gerrit.config.
override_keys="auth.loginUrl auth.logoutUrl auth.loginText auth.httpPasswordFallbackEnabled chart.siteUpgrade.mode chart.saml.profile"

# Each file in GERRIT_RUNTIME_OVERRIDES, the mounted ConfigMap, names
# a <section>.<key> or <section>.<subsection>.<key> of gerrit.config:
# a non-empty value sets that key, an empty one removes it. Any other
# name is ignored, and only its name is logged. Hidden entries, the
# kubelet's ..data links, are skipped; an absent or empty directory,
# as a missing optional ConfigMap mounts, changes nothing.
apply_overrides() {
  dir=${GERRIT_RUNTIME_OVERRIDES:-}
  if [ -z "$dir" ] || [ ! -d "$dir" ]; then
    return 0
  fi
  # git config writes through <file>.lock and fails while one exists
  rm -f "$config.lock"
  for file in "$dir"/*; do
    [ -f "$file" ] || continue
    key=${file##*/}
    case " $override_keys " in
      *" $key "*) ;;
      *)
        echo "Runtime override $key is not an allowed key; ignored" >&2
        continue
        ;;
    esac
    case $key in
      chart.*) continue ;;
    esac
    value=$(cat "$file")
    # A boolean key takes only true or false, so a typing mistake never
    # reaches gerrit.config; the value is not logged
    if [ "$key" = auth.httpPasswordFallbackEnabled ]; then
      case $value in
        "" | true | false) ;;
        *)
          echo "Runtime override $key is not true or false; ignored" >&2
          continue
          ;;
      esac
    fi
    if [ -n "$value" ]; then
      git config -f "$config" --replace-all "$key" "$value"
      echo "Runtime override: set $key = $value"
    else
      # Exit status 5: the key was not set
      git config -f "$config" --unset-all "$key" || [ "$?" -eq 5 ]
      echo "Runtime override: removed $key"
    fi
  done
}

# chart.saml.profile in the runtime overrides names one of the SAML
# profiles the chart rendered as saml-profile-<name>.config: its
# section replaces the whole [saml] section of etc/gerrit.config, and
# .chart/saml-profile records the name, from which render-config writes
# that profile's keystore passwords to secure.config. Empty or absent
# leaves the default profile the render installed. A name the render
# holds no profile for is logged and also leaves the default profile,
# so a typing mistake never leaves the site without sign-in; the name
# is logged only when it is a valid profile name.
#
# A profile with its own keystore Secret names etc/samlKeystore-<name>.jks,
# which the chart owns: site-init copies the keystore there from
# GERRIT_SAML_KEYSTORES, where the chart mounts each such profile's as
# samlKeystore-<name>.jks, so the site volume holds it as a regular
# file and a backup carries the keystore Gerrit uses. Each start first
# removes every profile's copy, and the one the last start recorded,
# so only the chosen profile's stays.
saml_profile_marker="$site/.chart/saml-profile"
# .chart/config-pending marks a start part way through installing the
# configuration and choosing the SAML profile, while gerrit.config and
# .chart/saml-profile may come from different profiles: site-backup
# skips a site holding it. A start that stops part way leaves it, so
# backups wait for the next start that gets through.
config_pending="$site/.chart/config-pending"
remove_saml_keystores() {
  for section in "$rendered"/saml-profile-*.config; do
    if [ -f "$section" ]; then
      old=${section##*/saml-profile-}
      rm -f "$site/etc/samlKeystore-${old%.config}.jks"
    fi
  done
  if [ -f "$saml_profile_marker" ]; then
    old=$(cat "$saml_profile_marker")
    case $old in
      "" | *[!abcdefghijklmnopqrstuvwxyz0123456789-]* | -* | *-) ;;
      *) rm -f "$site/etc/samlKeystore-$old.jks" ;;
    esac
  fi
}
apply_saml_profile() {
  name=""
  dir=${GERRIT_RUNTIME_OVERRIDES:-}
  if [ -n "$dir" ] && [ -f "$dir/chart.saml.profile" ]; then
    name=$(cat "$dir/chart.saml.profile")
  fi
  remove_saml_keystores
  rm -f "$saml_profile_marker"
  if [ -z "$name" ]; then
    return 0
  fi
  case $name in
    *[!abcdefghijklmnopqrstuvwxyz0123456789-]* | -* | *-)
      echo "Runtime override chart.saml.profile is not a profile name; keeping the default SAML profile" >&2
      return 0
      ;;
  esac
  profile="$rendered/saml-profile-$name.config"
  if [ ! -f "$profile" ]; then
    echo "Runtime override chart.saml.profile names no SAML profile: $name; keeping the default SAML profile" >&2
    return 0
  fi
  own="etc/samlKeystore-$name.jks"
  if [ "$(git config -f "$profile" --get saml.keystorePath || true)" = "$own" ]; then
    keystore="${GERRIT_SAML_KEYSTORES:-}/samlKeystore-$name.jks"
    if [ -z "${GERRIT_SAML_KEYSTORES:-}" ] || [ ! -f "$keystore" ]; then
      echo "SAML profile $name: its keystore is not mounted; keeping the default SAML profile" >&2
      return 0
    fi
    rm -f "$site/$own.new"
    (umask 077 && cp "$keystore" "$site/$own.new")
    mv -f "$site/$own.new" "$site/$own"
  fi
  rm -f "$config.lock"
  # Exit status 128: the render has no [saml] section to remove
  git config -f "$config" --remove-section saml || [ "$?" -eq 128 ]
  if [ -n "$(tail -c 1 "$config")" ]; then
    echo >>"$config"
  fi
  cat "$profile" >>"$config"
  mkdir -p "$site/.chart"
  printf '%s\n' "$name" >"$saml_profile_marker"
  echo "SAML profile: $name"
}

# .chart/initialised records that "gerrit init" succeeded on this
# site: site-init writes it after its own init, site-import after an
# import's init and reindex.
initialised="$site/.chart/initialised"

# An initialised site, or one an upgrade left without its marker:
# compare its release with the image's and act on siteUpgrade.mode
# before the binaries or configuration change, so a refusal leaves
# the site's binaries and configuration as they were. An accepted
# upgrade installs them itself, under the backup lock, writes the
# marker and exits 3, so the installs and the init below then skip:
# repeating the installs after the lock is released would let a
# backup copy a site part way through them. site-import's
# prepare-only run, and the upgrade's own, never get here.
upgraded=""
if [ -z "${GERRIT_SITE_PREPARE_ONLY:-}" ] &&
  { [ -f "$initialised" ] || [ -f "$site/.chart/upgrade-pending" ]; }; then
  rc=0
  python3 "$(dirname "$0")/site-upgrade.py" || rc=$?
  case $rc in
    0) ;;
    3) upgraded=1 ;;
    *) exit "$rc" ;;
  esac
fi

if [ -z "$upgraded" ]; then
  install_binaries
  (umask 077 && mkdir -p "$site/.chart" && : >"$config_pending")
  install_config
  apply_overrides
  apply_saml_profile
  rm -f "$config_pending"
fi

# site-import runs this far on an imported site before its own
# "gerrit init", so init and reindex load the image's jars and the
# configuration the site will run with
if [ -n "${GERRIT_SITE_PREPARE_ONLY:-}" ]; then
  echo "Prepared the Gerrit site in $site"
  exit 0
fi

# The launcher unpacks into ~/.gerritcodereview, and the gerrit
# user's home is the image's read-only /var/gerrit, so point it at /tmp
gerrit_war() {
  java -Duser.home=/tmp \
    --add-opens java.base/java.net=ALL-UNNAMED \
    --add-opens java.base/java.lang.invoke=ALL-UNNAMED \
    -jar "$site/bin/gerrit.war" "$@"
}

# Without .chart/initialised, init runs, again if an earlier start
# failed part way: it is idempotent on a partial site, whatever
# repositories that start left. Init runs on the rendered
# configuration, so a set serverId becomes the site's ID; the render
# is then installed again over whatever init added.
if [ ! -f "$initialised" ]; then
  echo "Initialising the Gerrit site in $site"
  gerrit_war init --batch --no-auto-start -d "$site"
  have_id=$(site_id)
  (umask 077 && mkdir -p "$site/.chart" && : >"$config_pending")
  install_config
  apply_overrides
  apply_saml_profile
  rm -f "$config_pending"
  version=$(gerrit_war version | sed -n 's/^gerrit version //p')
  (
    umask 077
    mkdir -p "$site/.chart"
    printf '{"gerritVersion": %s, "initialisedAt": "%s"}\n' \
      "$([ -n "$version" ] && printf '"%s"' "$version" || echo null)" \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$initialised.new"
  )
  mv -f "$initialised.new" "$initialised"
fi

# Next to the marker, so its presence says the site is initialised:
# the backup CronJob serialises its runs with a flock on this file,
# which it opens through its read-only mount of the site, and skips a
# site without it. It is owned by the Gerrit user, which a
# kubelet-created subPath would not be.
lock_dir="$site/.chart/backup-lock"
(umask 077 && mkdir -p "$lock_dir" && touch "$lock_dir/lock")
chmod 0700 "$lock_dir"

# The render refuses a hooks.path in a directory Gerrit or the chart
# keeps anything else in (gerrit.hooksPath in _helpers.tpl), but a
# link on the site, such as an imported alias -> ., can still lead
# there or out of the site, and the cleanup below would empty it.
# Refuse a directory that resolves outside the site, under a hidden
# or reserved top-level name, or under where a reserved name leads,
# and one holding a link a reserved name resolves through, such as
# hooks/store in data -> hooks/store -> ../store, which the cleanup
# would remove.
hooks_reserved="bin cache data db etc events-db git index lib logs plugins static tmp"

# Succeeds when resolving the relative path $2 from the physical
# directory $1, one component at a time, follows a link that lies
# directly in the physical directory $3
resolves_through() {
  r_dir=$1
  r_rest=$2
  r_links=0
  while [ -n "$r_rest" ]; do
    r_comp=${r_rest%%/*}
    case $r_rest in
      */*) r_rest=${r_rest#*/} ;;
      *) r_rest="" ;;
    esac
    case $r_comp in
      "" | .) continue ;;
      ..)
        r_dir=${r_dir%/*}
        r_dir=${r_dir:-/}
        continue
        ;;
    esac
    r_path=${r_dir%/}/$r_comp
    if [ -L "$r_path" ]; then
      if [ "$r_dir" = "$3" ]; then
        return 0
      fi
      r_links=$((r_links + 1))
      if [ "$r_links" -gt 40 ]; then
        return 1
      fi
      r_target=$(readlink "$r_path")
      case $r_target in
        /*) r_dir=/ ;;
      esac
      r_rest=$r_target${r_rest:+/$r_rest}
    elif [ -d "$r_path" ]; then
      r_dir=$r_path
    else
      return 1
    fi
  done
  return 1
}

check_hooks_dir() {
  real_site=$(cd -P "$site" && pwd)
  real=$(cd -P "$1" && pwd)
  top=""
  case $real in
    "$real_site"/*)
      top=${real#"$real_site"/}
      top=${top%%/*}
      ;;
  esac
  bad=""
  case $top in
    "" | .*) bad=1 ;;
  esac
  for name in $hooks_reserved; do
    if [ "$top" = "$name" ]; then
      bad=1
    elif reserved=$(cd -P "$site/$name" 2>/dev/null && pwd); then
      case $real/ in
        "$reserved"/*) bad=1 ;;
      esac
    fi
  done
  if [ -n "$bad" ]; then
    echo "ERROR: hooks.path $GERRIT_HOOKS_PATH leads to $real, not a hooks directory of the site's own" >&2
    exit 1
  fi
  for name in $hooks_reserved; do
    if resolves_through "$real_site" "$name" "$real"; then
      echo "ERROR: hooks.path $GERRIT_HOOKS_PATH holds a link $name resolves through, which the hooks cleanup would remove" >&2
      exit 1
    fi
  done
}

# The hooks directory holds exactly the hooks the values name: links
# to the gerrit-to-platform entry points, then hooks.scripts. Hooks
# disabled leave the directory alone, since the plugin is not loaded.
install_hooks() {
  dir="$site/$GERRIT_HOOKS_PATH"
  mkdir -p "$dir"
  check_hooks_dir "$dir"
  find "$dir" -mindepth 1 -maxdepth 1 ! -type d -exec rm -f {} +
  set -f
  # shellcheck disable=SC2086
  for name in ${GERRIT_G2P_HOOKS:-}; do
    target="$tools_bin/$name"
    if [ ! -f "$target" ]; then
      echo "ERROR: $target is not in the image" >&2
      exit 1
    fi
    ln -s "$target" "$dir/$name"
  done
  set +f
  if [ -d "$hook_scripts" ]; then
    for src in "$hook_scripts"/*; do
      [ -f "$src" ] || continue
      cp "$src" "$dir/${src##*/}"
      chmod 0755 "$dir/${src##*/}"
    done
  fi
}

# gerrit-to-platform reads its INI, and the replication.config it
# finds remotes in, from $XDG_CONFIG_HOME/gerrit_to_platform, which
# the Gerrit container points at the site. The INI holds credentials:
# it is written at mode 0600 and removed once g2p is disabled.
install_g2p() {
  g2p_dir="$site/.config/gerrit_to_platform"
  ini="$g2p_dir/gerrit_to_platform.ini"
  if [ -z "${GERRIT_G2P_INI:-}" ]; then
    rm -f "$ini" "$g2p_dir/replication.config"
    return
  fi
  mkdir -p "$g2p_dir"
  chmod 0700 "$g2p_dir"
  rm -f "$ini.new"
  (umask 077 && cp "$GERRIT_G2P_INI" "$ini.new")
  chmod 0600 "$ini.new"
  mv -f "$ini.new" "$ini"
  ln -sfn /var/gerrit/etc/replication.config "$g2p_dir/replication.config"
}

if [ -n "${GERRIT_HOOKS_PATH:-}" ]; then
  install_hooks
fi
install_g2p

echo "Gerrit site in $site is ready; backups may run"
