# Endpoint allowed actions configuration creator

**No command line options are required.** Run the script and follow the prompts
to choose which response actions and scripts your Endpoints may run, then print
or save the configuration. For convenience or automation, you can also supply
settings as arguments. Any choices you leave out are requested interactively.

The script creates a configuration value to copy into your Endpoint policy's
`<os>.advanced.response_actions.allowed_actions` option. The value is signed with
your key and stamped with the time it was created. The first value an Endpoint
accepts pins your signing key: later values must be signed by the same key and
must be newer than the value the Endpoint already has, so an older value can't
be replayed. Removing the option or supplying an invalid value fails the policy
and keeps the last accepted configuration in effect.

The time comes from the `Date` header of `https://www.elastic.co`, not from the
clock of the computer running the script. If this computer's clock were ahead,
Endpoints would reject every later value until that time passed. When the server
can't be reached, for example on an offline computer, the script shows the
local time and asks whether to use it. Answer yes only if that time is correct.
Without a confirmation, for example when no answer can be read, no value is
created. The script uses the proxy set in the `https_proxy` environment variable.

## Get started

You need Python 3. To create configurations, install the required package once:

```text
python3 -m pip install cryptography
```

Open a terminal in the directory containing the script, then run:

```text
python3 elastic-endpoint-allowed-actions.py
```

On Windows, use `py -3` (or `python`) in place of `python3`. The script works in
bash, Windows Command Prompt, and PowerShell. All examples below assume you are
in the script's directory. Put paths containing spaces in quotes.

The script guides you through these steps:

1. **Check your signing keys.** If the key directory has no keys, for example on
   the first run, the script says so and asks whether to create the keys needed
   to authorize configuration changes. If you agree, enter a password to protect
   the private key, or press Enter to leave it without a password. Later runs
   reuse the keys and ask for the password if needed. It always shows the paths
   of the keys it created or uses.
2. **Choose allowed actions.** Choose `all`, `none`, or choose `list` and
   approve each action individually. For a list, the script reports the number
   of actions selected.
3. **Choose allowed scripts.** If `runscript` is enabled, choose `all`, `none`
   or `list`. For a list, enter one SHA-256 script hash per line, then press
   Enter on an empty line to finish. Invalid or duplicate hashes are rejected so
   you can correct them and continue. If `runscript` is disabled, this step is
   skipped and no scripts are allowed.
4. **Add an optional comment.** Enter a short note, for example why the
   configuration changed, or press Enter to skip. The comment is shown when the
   value is decoded. This prompt is only shown in an interactive terminal; use
   `--comment` to supply it otherwise.
5. **Print or save the value.** Choose whether to save to a file or print to the
   terminal. When saving, enter a path or accept the suggested filename,
   `YYYY-MM-DD_HH-MM-SS_allowed_actions.txt`. An existing output file is replaced.
6. **Apply the configuration.** Copy the generated value into the advanced policy
   option. When copying from the terminal, copy only the configuration value.

## Keep your signing keys

**Back up your keys and keep them secure.** You need the same keys to change this
setting on Endpoints that already use it. If the keys are lost, those Endpoints
must be re-enrolled before you can use a new key.

The default location is `.elastic-endpoint-allowed-actions` in your home
directory. It contains `private_key.pem` and `public_key.pem`. Do not share the
private key or copy it into your policy. Restrict access to the key directory to
authorized users, whether or not you protect the private key with a password.

New keys are only created after you confirm it, and their password is always
entered at the prompt. If the keys are missing and the script doesn't run in a
terminal, it stops with an error instead of creating them: restore the keys from
your backup, or run the script in a terminal to create new ones.

When creating keys, a nonempty password must be entered twice to confirm it.
Passwords are hidden as you type. If you enter an incorrect password when opening
an existing key, you can try again or press Ctrl+C to cancel. Keep the password
safe: losing it has the same effect as losing the private key.

Use `--key-dir PATH` to create or reuse keys in a different directory. If you
already have a PEM elliptic curve key pair on the P-256, P-384 or P-521 curve,
supply both `--private-key PATH` and `--public-key PATH` instead. Password-protected private keys are supported. The
script stops if the keys are incomplete or do not match; it does not replace them.
If one of the keys is missing, the script reports it and stops. Restore the key
from your backup. A missing public key can also be derived from the private key,
for example with OpenSSL, which asks for the password of a protected key:

```bash
openssl pkey -in private_key.pem -pubout -out public_key.pem
```

### Supply the password for automation

To open a password-protected private key without a prompt, put the password in
an environment variable and pass its name with `--key-password-env NAME`. The
script doesn't use a predefined variable. Keys without a password are used as
they are, and new keys always ask for their password at the prompt.

For example, in bash:

```bash
export ALLOWED_ACTIONS_KEY_PASSWORD='your-password'
python3 elastic-endpoint-allowed-actions.py --key-password-env ALLOWED_ACTIONS_KEY_PASSWORD --actions none --comment "Block all response actions" --output allowed_actions.txt
```

In PowerShell:

```powershell
$env:ALLOWED_ACTIONS_KEY_PASSWORD = 'your-password'
```

In Windows Command Prompt:

```bat
set "ALLOWED_ACTIONS_KEY_PASSWORD=your-password"
```

For automated jobs, supply the variable through your automation system's secret
settings. If the variable is missing or empty, or can't unlock the key, the
script exits with an error instead of prompting. Without `--key-password-env`,
the script asks for the password in a terminal and stops with an error
otherwise. Reading a configuration with `--decode` or `--decode-file` never
needs the password.

## Use arguments for convenience or automation

You can combine arguments with interactive prompts. For example, choose all
actions in advance, answer the script permission prompt, and print the result:

```text
python3 elastic-endpoint-allowed-actions.py --actions all --output -
```

To run without prompts, supply `--actions` and `--output`, plus `--script-hashes`
if `runscript` is enabled, and optionally `--comment`. Also pass `--key-password-env` when
opening a password-protected key. The keys must already exist: create them once
in a terminal first. For example:

```text
python3 elastic-endpoint-allowed-actions.py --actions isolate,get-file,runscript --script-hashes hashes.txt --comment "Approved deploy scripts" --output allowed_actions.txt
```

To allow no actions and save the value without prompts:

```text
python3 elastic-endpoint-allowed-actions.py --actions none --output allowed_actions.txt
```

`--output -` prints the value instead of saving it. Status messages, including
key paths and counts, are sent separately to standard error so automated tools
can capture the value from standard output.

For a summary of all options, run:

```text
python3 elastic-endpoint-allowed-actions.py --help
```

### Action names

`--actions` accepts `all`, `none`, or a comma-separated list of these names. Names are case-sensitive; unrecognized
names cause an error.

```text
execute, runscript, get-file, upload, isolate, processes, kill-process,
suspend-process, memory-dump, scan, cancel
```

### Prepare a script hash file

Use `--script-hashes PATH` to load allowed script hashes from a text file instead
of entering them at the prompts. Save the file as UTF-8 with one SHA-256 hash per
line. Blank lines and comments beginning with `#` are allowed:

```text
# my command script v1
aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa # some details

# my command script v2
bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
```

Replace these example hashes with the SHA-256 hashes of your scripts. Each hash
must contain exactly 64 hexadecimal characters. The script converts uppercase
letters to lowercase and reports how many hashes it imported. Invalid or
duplicate hashes cause the import to stop with an error, including duplicates
that differ only in letter case. You can allow up to 1000 script hashes.

An empty file allows no scripts. If `runscript` is disabled, the hash file is
ignored. To allow every script, choose `all` at the interactive script prompt.

Endpoint accepts an action list containing names it doesn't know yet, so a value
created by a newer version of this script can be applied to older Endpoints.

## Read an existing configuration

To see which actions and scripts a saved configuration allows, run:

```text
python3 elastic-endpoint-allowed-actions.py --decode-file allowed_actions.txt
```

You can also pass a copied configuration value directly:

```text
python3 elastic-endpoint-allowed-actions.py --decode BASE64_VALUE
```

Use either option, not both. Reading a configuration requires only Python 3;
you do not need the signing keys or the `cryptography` package. The report
starts with the date and time the value was generated (UTC) and its comment,
followed by the allowed actions and scripts, with each script hash on its own
line. It does not verify the configuration's signature.

