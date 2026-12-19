#!/usr/bin/env python3
# Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
# or more contributor license agreements. You may not install, use, modify,
# or distribute this file unless you have a valid commercial license from
# Elasticsearch B.V. or one of its affiliates. If you are interested in
# obtaining Elastic's permission to use this file, please contact
# elastic_license@elastic.co.

"""Create or inspect a signed Elastic Endpoint allowed response actions policy value."""

import argparse
import base64
import binascii
import email.utils
import getpass
import http.client
import json
import os
import re
import sys
import textwrap
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


# Action names accepted by the response console.
ALLOWED_ACTIONS = (
    "cancel",
    "execute",
    "get-file",
    "isolate",
    "kill-process",
    "memory-dump",
    "processes",
    "runscript",
    "scan",
    "suspend-process",
    "upload",
)
FORMAT_VERSION = 1
# Curves accepted by Endpoint, including its FIPS builds
FIPS_CURVES = ("secp256r1", "secp384r1", "secp521r1")
MAX_SCRIPT_HASHES = 1000
# Longer comments are silently truncated, at a character boundary, to keep the value small.
MAX_COMMENT_BYTES = 16 * 1024
DEFAULT_KEY_DIR_NAME = ".elastic-endpoint-allowed-actions"
# Endpoint only accepts a value newer than the one it has, a value stamped by a clock running ahead
# would block every later value. The Date header of this server stamps the value instead.
TIME_SOURCE_URL = "https://www.elastic.co"
TIME_SOURCE_TIMEOUT_SECONDS = 10
KEY_WARNING = (
    "Back up and retain these keys securely. If you lose them, you cannot change this policy on existing Endpoints."
)


def encode_json(value):
    return base64.b64encode(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).decode("ascii")


def decode_json(value):
    try:
        decoded = json.loads(base64.b64decode(value, validate=True))
    except (ValueError, binascii.Error, UnicodeError) as exc:
        raise ValueError("Expected a base64-encoded JSON object") from exc
    if not isinstance(decoded, dict):
        raise ValueError("Expected a JSON object")
    return decoded


def format_timestamp(moment):
    """Elasticsearch date format (UTC, millisecond precision), ordered by plain string comparison."""
    moment = moment.astimezone(timezone.utc)  # noqa: UP017 - datetime.UTC requires Python 3.11
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def timestamp_now():
    return format_timestamp(datetime.now(timezone.utc))  # noqa: UP017 - datetime.UTC requires Python 3.11


def server_timestamp(url=TIME_SOURCE_URL):
    """The time from the Date header of an HTTPS response.

    A cache may serve a stored response with its original Date (RFC 9111), no-cache makes it
    revalidate with the server first. Age isn't added: caches that set Date when they respond, like
    the one in front of www.elastic.co, send it too, and adding it would stamp a time ahead.
    """
    request = urllib.request.Request(url, method="HEAD", headers={"Cache-Control": "no-cache", "Pragma": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=TIME_SOURCE_TIMEOUT_SECONDS) as response:
            date = response.headers.get("Date")
    except urllib.error.HTTPError as exc:
        # An error response still carries the time
        date = exc.headers.get("Date") if exc.headers else None
    if not date:
        raise ValueError("no Date header in the response")
    try:
        moment = email.utils.parsedate_to_datetime(date)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid Date header {date!r}") from exc
    if moment.tzinfo is None:
        raise ValueError(f"invalid Date header {date!r}")
    return format_timestamp(moment)


def signing_timestamp():
    """The time from TIME_SOURCE_URL, or the local time once confirmed. None when not confirmed."""
    try:
        timestamp = server_timestamp()
    except (OSError, ValueError, http.client.HTTPException) as exc:
        # A clock far off fails the certificate validation too
        reason = getattr(exc, "reason", None) or exc
        timestamp = timestamp_now()
        print(
            f"Unable to receive timestamp from {TIME_SOURCE_URL}:\n"
            f"  Error: {reason}\n"
            f"  Current time on this host: {timestamp}",
            file=sys.stderr,
        )
        if not prompt_yes_no("Use the current time from this host?", on_stderr=True):
            return None
        return timestamp
    print(f"Using timestamp:\n  Time: {timestamp}\n  Obtained from: {TIME_SOURCE_URL}", file=sys.stderr)
    return timestamp


def validate_timestamp(value):
    if not isinstance(value, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", value) is None:
        raise ValueError(f"Invalid timestamp: {value!r}, expected YYYY-MM-DDTHH:MM:SS.sssZ")
    return value


def encode_comment(comment):
    encoded = comment.encode("utf-8")[:MAX_COMMENT_BYTES]
    # A truncated multi-byte character is dropped
    encoded = encoded.decode("utf-8", errors="ignore").encode("utf-8")
    return base64.b64encode(encoded).decode("ascii")


def decode_comment(value):
    if not isinstance(value, str):
        raise ValueError("comment must be a base64 string")
    try:
        return base64.b64decode(value, validate=True).decode("utf-8")
    except (ValueError, binascii.Error, UnicodeError) as exc:
        raise ValueError("comment must be a base64 string") from exc


def parse_actions(value):
    """Return 'all' or a list; 'none' is the explicitly empty list."""
    if value == "all":
        return value
    if value == "none" or not value.strip():
        return []
    actions = [action.strip() for action in value.split(",")]
    unknown = set(actions) - set(ALLOWED_ACTIONS)
    if unknown:
        raise ValueError(f"Unknown actions: {', '.join(sorted(unknown))}. Known actions: {', '.join(ALLOWED_ACTIONS)}")
    return sorted(set(actions))


def validate_hashes(hashes):
    hashes = list(hashes)
    if len(hashes) > MAX_SCRIPT_HASHES:
        raise ValueError(f"At most {MAX_SCRIPT_HASHES} script hashes are allowed")
    seen = set()
    for value in hashes:
        if not isinstance(value, str) or re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
            raise ValueError(f"Invalid SHA-256 script hash: {value!r}")
        normalized = value.lower()
        if normalized in seen:
            raise ValueError(f"Duplicate SHA-256 script hash: {normalized}")
        seen.add(normalized)
    return sorted(seen)


def read_hashes(path):
    """Read SHA-256 hashes, allowing blank lines and full or trailing # comments."""
    values = []
    with Path(path).open(encoding="utf-8-sig") as source:
        for line in source:
            value = line.partition("#")[0].strip().lower()
            if value:
                values.append(value)
                if len(values) > MAX_SCRIPT_HASHES:
                    raise ValueError(f"At most {MAX_SCRIPT_HASHES} script hashes are allowed")
    return validate_hashes(values)


def make_content(actions, scripts=(), comment=None, timestamp=None):
    """Build the signed content for CLI and EAF callers.

    all_actions/allowed_actions and all_scripts/allowed_scripts are exclusive: when all_* is true
    the allowed_* list is empty. Script hashes are only kept when runscript is allowed.
    """
    if isinstance(actions, str):
        actions = parse_actions(actions)
    else:
        actions = sorted(set(actions))
        if set(actions) - set(ALLOWED_ACTIONS):
            raise ValueError("Action list must contain only known action names")
    if actions != "all" and "runscript" not in actions:
        scripts = []
    if isinstance(scripts, str):
        if scripts == "none":
            scripts = []
        elif scripts != "all":
            raise ValueError("Scripts must be 'all', 'none' or a list of SHA-256 hashes")
    content = {
        "timestamp": validate_timestamp(timestamp if timestamp is not None else timestamp_now()),
        "all_actions": actions == "all",
        "allowed_actions": [] if actions == "all" else actions,
        "all_scripts": scripts == "all",
        "allowed_scripts": [] if scripts == "all" else validate_hashes(scripts),
    }
    if comment:
        content["comment"] = encode_comment(comment)
    return content


def crypto_modules():
    # Decode and --help work without any third-party packages.
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
    except ImportError as exc:
        raise ValueError("Creating values requires cryptography: python3 -m pip install cryptography") from exc
    return hashes, serialization, ec


def require_terminal(reason):
    # getpass reads the console on Windows, not standard input, so it would wait forever in automation.
    if not sys.stdin.isatty():
        raise ValueError(reason)


def new_key_password():
    """Always asked interactively, a password for new keys is never taken from the environment."""
    while True:
        password = getpass.getpass("New private key password (Enter for no password): ")
        if not password:
            return None
        if password == getpass.getpass("Confirm private key password: "):
            return password.encode("utf-8")
        print("Passwords do not match. Please try again.", file=sys.stderr)


def unreadable_key(path):
    return ValueError(
        f"Signing key {Path(path).resolve()} is unreadable or not a valid PEM key, it may be damaged or "
        "its creation interrupted. Restore it from your backup."
    )


def read_key(path):
    try:
        return Path(path).read_bytes()
    except OSError:
        raise unreadable_key(path) from None


def load_private_key(path, serialization, password_env=None):
    from cryptography.exceptions import UnsupportedAlgorithm

    pem = read_key(path)
    try:
        return serialization.load_pem_private_key(pem, password=None)
    except TypeError:
        # An encrypted key requires a password. Unencrypted keys ignore --key-password-env.
        pass
    except (ValueError, UnsupportedAlgorithm):
        raise unreadable_key(path) from None
    if password_env is not None:
        password = os.environ.get(password_env)
        if not password:
            raise ValueError(f"Private key is encrypted but environment variable {password_env} is not set")
        try:
            return serialization.load_pem_private_key(pem, password=password.encode("utf-8"))
        except ValueError:
            raise ValueError(f"Unable to unlock private key using {password_env}") from None
    require_terminal("Private key is encrypted, use --key-password-env to supply its password")
    while True:
        password = getpass.getpass("Private key password: ")
        if password:
            try:
                return serialization.load_pem_private_key(pem, password=password.encode("utf-8"))
            except ValueError:
                pass
        print("Unable to unlock private key. Please try again (Ctrl+C to cancel).", file=sys.stderr)


def check_key_pair(private_key, public_key, ec):
    if not isinstance(private_key, ec.EllipticCurvePrivateKey) or not isinstance(public_key, ec.EllipticCurvePublicKey):
        raise ValueError("Both keys must be elliptic curve PEM keys")
    if public_key.curve.name not in FIPS_CURVES:
        raise ValueError(f"Unsupported curve {public_key.curve.name}, use P-256, P-384 or P-521")
    if private_key.public_key().public_numbers() != public_key.public_numbers():
        raise ValueError("Public and private keys do not match")
    return private_key, public_key


def report_partial_key_pair(private_path, public_path):
    """Never replace a key: the other one may be in use."""
    private_path, public_path = Path(private_path), Path(public_path)
    if private_path.exists() != public_path.exists():
        missing = public_path if private_path.exists() else private_path
        raise ValueError(f"Signing key {missing.resolve()} is missing. Restore it from your backup.")


def load_keys(private_path, public_path, password_env=None):
    """Load a matching PEM EC pair."""
    _, serialization, ec = crypto_modules()
    from cryptography.exceptions import UnsupportedAlgorithm

    private_path, public_path = Path(private_path), Path(public_path)
    if private_path.resolve() == public_path.resolve():
        raise ValueError("Private and public key paths must differ")
    report_partial_key_pair(private_path, public_path)
    print(
        f"Using signing keys:\n  Private key: {private_path.resolve()}\n  Public key: {public_path.resolve()}",
        file=sys.stderr,
    )
    private_key = load_private_key(private_path, serialization, password_env)
    try:
        public_key = serialization.load_pem_public_key(read_key(public_path))
    except (ValueError, UnsupportedAlgorithm):
        raise unreadable_key(public_path) from None
    return check_key_pair(private_key, public_key, ec)


def create_keys(private_path, public_path):
    """Create a new P-256 pair, asking for its password; both paths must be absent."""
    _, serialization, ec = crypto_modules()
    private_path, public_path = Path(private_path), Path(public_path)
    if private_path.resolve() == public_path.resolve():
        raise ValueError("Private and public key paths must differ")
    report_partial_key_pair(private_path, public_path)
    # The paths are reported once the keys exist
    print("Generating signing keys:", file=sys.stderr)
    password = new_key_password()
    private_key = ec.generate_private_key(ec.SECP256R1())
    encryption = serialization.BestAvailableEncryption(password) if password else serialization.NoEncryption()
    private_pem = private_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption)
    public_pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    # Exclusive creation prevents accidental replacement, including concurrent invocations.
    fd = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as target:
        target.write(private_pem)
    with public_path.open("xb") as target:
        target.write(public_pem)
    print(
        f"Created elliptic curve key pair:\n  {private_path.resolve()}\n  {public_path.resolve()}",
        file=sys.stderr,
    )
    print(KEY_WARNING, file=sys.stderr)
    return check_key_pair(private_key, private_key.public_key(), ec)


def offer_new_keys(directory, private_path, public_path):
    """Missing keys are only created after the user confirms it in a terminal."""
    print(f"No signing keys found in {directory.resolve()}.", file=sys.stderr)
    require_terminal(
        "Run the script in a terminal to create new signing keys, or restore the existing keys from your backup"
    )
    if not prompt_yes_no(f"Create a new signing key pair in {directory.resolve()}?"):
        raise KeyboardInterrupt
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return create_keys(private_path, public_path)


def create_configuration(content, private_key, public_key):
    """Sign the ASCII base64 signed_content value with ECDSA/SHA-256 (DER signature)."""
    hashes, serialization, ec = crypto_modules()
    signed_content = encode_json(content)
    signature = private_key.sign(signed_content.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    result = {
        "version": FORMAT_VERSION,
        "public_key": public_key.public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode("ascii"),
        "signature": base64.b64encode(signature).decode("ascii"),
        "signed_content": signed_content,
    }
    value = encode_json(result)
    # Verify the serialized value with its embedded public key before handing it out.
    verify_configuration(value)
    return value


def verify_configuration(value):
    """Verify a generated envelope using its embedded key; return the signed object."""
    hashes, serialization, ec = crypto_modules()
    envelope = decode_json(value)
    check_version(envelope)
    key = serialization.load_pem_public_key(envelope["public_key"].encode("ascii"))
    if not isinstance(key, ec.EllipticCurvePublicKey):
        raise ValueError("Expected an elliptic curve public key")
    key.verify(
        base64.b64decode(envelope["signature"], validate=True),
        envelope["signed_content"].encode("ascii"),
        ec.ECDSA(hashes.SHA256()),
    )
    return decode_json(envelope["signed_content"])


def check_version(envelope):
    if envelope.get("version") != FORMAT_VERSION or isinstance(envelope.get("version"), bool):
        raise ValueError(f"Unsupported configuration version: {envelope.get('version')!r}")


def decode_report(value):
    """Describe the signed content without loading keys or checking its signature."""
    envelope = decode_json(value)
    check_version(envelope)
    if not isinstance(envelope.get("signed_content"), str):
        raise ValueError("Missing base64 signed_content string")
    content = decode_json(envelope["signed_content"])
    comment = decode_comment(content["comment"]) if "comment" in content else ""
    lines = [
        f"Generated: {validate_timestamp(content.get('timestamp'))}",
        f"Comment: {comment}" if comment else "Comment: (none)",
    ]
    for kind in ("actions", "scripts"):
        lines.append("")
        all_field, list_field = f"all_{kind}", f"allowed_{kind}"
        everything, setting = content.get(all_field), content.get(list_field)
        if not isinstance(everything, bool):
            raise ValueError(f"{all_field} must be true or false")
        if not isinstance(setting, list) or any(not isinstance(item, str) for item in setting):
            raise ValueError(f"{list_field} must be a list of strings")
        if everything and setting:
            raise ValueError(f"{list_field} must be empty when {all_field} is true")
        if kind == "scripts":
            validate_hashes(setting)
        if everything:
            lines.append(f"Allowed {kind}: all")
        else:
            lines.append(f"Allowed {kind}:" if setting else f"Allowed {kind}: none")
            if kind == "actions":
                lines.extend(f"{index}. {action}" for index, action in enumerate(setting, start=1))
            else:
                lines.extend(setting)
    return "\n".join(lines)


def prompt_mode(label):
    while True:
        answer = input(f"Allow {label}: [a]ll, [n]one or [l]ist? ").strip().lower()
        if answer in ("a", "all", "n", "none", "l", "list"):
            return {"a": "all", "n": "none", "l": "list"}.get(answer, answer)
        print("Enter all, none or list.", file=sys.stderr)


def prompt_yes_no(question, on_stderr=False):
    """on_stderr keeps the question off stdout, for prompts shown when stdout may carry the value."""
    while True:
        if on_stderr:
            print(f"{question} [y/N] ", end="", file=sys.stderr, flush=True)
            answer = input("").strip().lower()
        else:
            answer = input(f"{question} [y/N] ").strip().lower()
        if answer in ("", "n", "no", "y", "yes"):
            return answer in ("y", "yes")
        print("Enter yes or no.", file=sys.stderr)


def new_section():
    """Separates the interactive steps with a blank line."""
    print(file=sys.stderr)


def prompt_actions():
    mode = prompt_mode("actions")
    if mode != "list":
        return [] if mode == "none" else mode
    return [action for action in ALLOWED_ACTIONS if prompt_yes_no(f"Allow {action}?")]


def prompt_scripts():
    mode = prompt_mode("runscript scripts")
    if mode != "list":
        return [] if mode == "none" else mode
    print("Enter one SHA-256 hash per line; finish with an empty line.", file=sys.stderr)
    values = []
    while True:
        value = input("SHA-256: ").strip().lower()
        if not value:
            return validate_hashes(values)
        try:
            validate_hashes([value])
            if value in values:
                raise ValueError(f"Duplicate SHA-256 script hash: {value}")
        except ValueError as exc:
            print(f"Error: {exc}. Please try again.", file=sys.stderr)
            continue
        if len(values) == MAX_SCRIPT_HASHES:
            raise ValueError(f"At most {MAX_SCRIPT_HASHES} script hashes are allowed")
        values.append(value)


def prompt_comment():
    return input("Optional comment (Enter to skip): ").strip()


class HelpFormatter(argparse.RawDescriptionHelpFormatter):
    def _split_lines(self, text, width):
        # Keep hyphenated action names intact when wrapping terminal help.
        return textwrap.wrap(text, width, break_on_hyphens=False)


def build_parser():
    parser = argparse.ArgumentParser(
        formatter_class=HelpFormatter,
        description=(
            "Create a signed base64 value for Elastic Endpoint's\n"
            "<os>.advanced.response_actions.allowed_actions policy option. The value limits which\n"
            "response actions Endpoint accepts and which scripts the runscript action may run.\n"
            "Endpoint pins the signing key of the first value it accepts and only accepts later\n"
            "values signed by the same key with a newer timestamp.\n\n"
            "Run without options to be guided through each choice. Options skip the matching prompt."
        ),
        epilog=(
            f"Known actions: {', '.join(ALLOWED_ACTIONS)}.\n"
            "\n"
            "Script hash file format: UTF-8 text, one SHA-256 hash (64 hex characters) per line.\n"
            "Blank lines, full line # comments and trailing # comments after a hash are allowed:\n"
            "  # deploy script v2\n"
            "  <sha256> # approved by ...\n"
            "The file is ignored when runscript is not allowed.\n\n"
            "Keep the signing keys: losing them requires re-installing existing Agents to change keys.\n"
            "Missing keys are only created after confirming it in a terminal, which also asks for\n"
            "the password of the new private key."
        ),
    )
    parser.add_argument("--actions", help="all, none, or a comma-separated list of known actions (see below)")
    parser.add_argument(
        "--script-hashes",
        type=Path,
        help=(
            f"File with at most {MAX_SCRIPT_HASHES} unique SHA-256 hashes of scripts runscript may run "
            "(format below); otherwise prompt for script permissions"
        ),
    )
    parser.add_argument("--comment", help="Optional comment stored in the value; otherwise prompt for it")
    parser.add_argument(
        "--key-dir",
        type=Path,
        help=f"Directory with private_key.pem and public_key.pem (default: ~/{DEFAULT_KEY_DIR_NAME})",
    )
    parser.add_argument("--private-key", type=Path, help="Existing PEM EC private key (requires --public-key)")
    parser.add_argument("--public-key", type=Path, help="Existing PEM EC public key (requires --private-key)")
    parser.add_argument(
        "--key-password-env",
        metavar="NAME",
        help="Environment variable holding the password of an existing encrypted private key",
    )
    parser.add_argument(
        "--output", type=Path, help="Save value to this file without prompting; use --output - to print"
    )
    decode = parser.add_mutually_exclusive_group()
    decode.add_argument(
        "--decode", metavar="VALUE", help="Report an existing base64 value without verifying its signature"
    )
    decode.add_argument(
        "--decode-file",
        type=Path,
        metavar="PATH",
        help="Read an existing base64 value from a file and report it without verifying its signature",
    )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.decode is not None or args.decode_file is not None:
            value = (
                args.decode_file.read_text(encoding="utf-8-sig").strip()
                if args.decode_file is not None
                else args.decode
            )
            print(decode_report(value))
            return 0
        if bool(args.private_key) != bool(args.public_key):
            raise ValueError("--private-key and --public-key must be supplied together")
        if args.key_dir and args.private_key:
            raise ValueError("Use either --key-dir or --private-key with --public-key")
        if args.private_key:
            private_path, public_path = args.private_key, args.public_key
            private_key, public_key = load_keys(private_path, public_path, args.key_password_env)
        else:
            directory = args.key_dir or Path.home() / DEFAULT_KEY_DIR_NAME
            private_path, public_path = directory / "private_key.pem", directory / "public_key.pem"
            if not private_path.exists() and not public_path.exists():
                private_key, public_key = offer_new_keys(directory, private_path, public_path)
            else:
                private_key, public_key = load_keys(private_path, public_path, args.key_password_env)
        if args.actions is not None:
            actions = parse_actions(args.actions)
        else:
            new_section()
            actions = prompt_actions()
        if isinstance(actions, list):
            print(f"Number of allowed actions: {len(actions)}", file=sys.stderr)
        scripts = []
        if actions == "all" or "runscript" in actions:
            if args.script_hashes is not None:
                scripts = read_hashes(args.script_hashes)
                print(f"Imported {len(scripts)} script hashes.", file=sys.stderr)
            else:
                new_section()
                scripts = prompt_scripts()
        comment = args.comment
        if comment is None:
            # Pipes and automation don't get the optional prompt, they supply --comment.
            comment = ""
            if sys.stdin.isatty():
                new_section()
                comment = prompt_comment()
        if sys.stdin.isatty():
            new_section()
        timestamp = signing_timestamp()
        if timestamp is None:
            print("Cancelled; no configuration was emitted.", file=sys.stderr)
            return 1
        content = make_content(actions, scripts, comment=comment, timestamp=timestamp)
        value = create_configuration(content, private_key, public_key)
        output = args.output
        if output is None:
            new_section()
            if prompt_yes_no("Save the generated value to a file?"):
                suggestion = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_allowed_actions.txt")
                output = Path(input(f"Output path [{suggestion}]: ").strip() or suggestion)
            else:
                output = Path("-")
        if output == Path("-"):
            print(value)
        else:
            for key_path in (private_path, public_path):
                if output.resolve() == key_path.resolve() or (output.exists() and output.samefile(key_path)):
                    raise ValueError("Output must not overwrite a signing key")
            output.write_text(value + "\n", encoding="utf-8")
            print(f"Saved configuration to {output}", file=sys.stderr)
        return 0
    except (ValueError, OSError, TypeError) as exc:
        parser.error(str(exc))
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled; no configuration was emitted.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
