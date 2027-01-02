"""Install the BenchForge preset and workbench into a profile."""
import argparse
from datetime import datetime
from datetime import timezone
from pathlib import Path
import shutil
import yaml
from profile_migration import migrate_profile
from profile_migration import base

Loader, Dumper = base.Loader, base.Dumper


# Generate presets via migration merge, creating a timestamped backup before atomically replacing the existing profile.
def install(profile, preset):
    current = yaml.load(profile.read_text(encoding='utf-8'), Loader=Loader) or []
    generated = yaml.load(preset.read_text(encoding='utf-8'), Loader=Loader)
    current = migrate_profile(current, generated)
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    backup = profile.with_name(profile.name + '.before-benchforge-' + timestamp)
    shutil.copy2(profile, backup)
    temporary = profile.with_name(profile.name + '.benchforge-new')
    temporary.write_text(yaml.dump(current, Dumper=Dumper, sort_keys=False, allow_unicode=True),
                          encoding='utf-8')
    shutil.copymode(profile, temporary)
    temporary.replace(profile)
    return backup


# Resolve profile and preset file locations, execute installation, and report backup paths.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', required=True, type=Path)
    parser.add_argument('--preset', required=True, type=Path)
    args = parser.parse_args()
    print('Installed BenchForge preset and workbench; backup:', install(args.profile, args.preset))


if __name__ == '__main__':
    main()
