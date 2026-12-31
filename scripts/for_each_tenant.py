"""Runs one maintenance script once per tenant of this deployment.

The maintenance scripts work on one tenant, TENANT_ID. With TENANTS_FILE a deployment serves
several, and a scheduled job has to cover each of them:

    python scripts/for_each_tenant.py verify_audit_chain.py
    python scripts/for_each_tenant.py expire_documents.py --older-than-days 2555 --apply

Every run gets the tenant's own configuration, its legal holds included. A failure does not stop
the runs for the other tenants. Without TENANTS_FILE this is the same as running the script itself.

legal_holds.py runs here only with import-file or list, for the same reason as purge_claim.py below.

Only scripts that make sense for every tenant are accepted. purge_claim.py is not: a claim id names
a different claim in each tenant. Run that one with TENANT_ID set to the tenant you mean.

Exit code 0 when every run succeeded, otherwise the first failing run's code.
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SCRIPTS = ("archive_audit_log.py", "collect_source_garbage.py", "expire_documents.py", "legal_holds.py",
           "reconcile_storage.py", "reembed_documents.py", "verify_audit_chain.py")


def main(argv=None) -> int:
    from config import get_settings

    arguments = sys.argv[1:] if argv is None else list(argv)
    if not arguments or Path(arguments[0]).name not in SCRIPTS:
        print(f"{__doc__}\nScripts: {', '.join(SCRIPTS)}", file=sys.stderr)
        return 2
    if Path(arguments[0]).name == "legal_holds.py" and arguments[1:2] not in (["import-file"], ["list"]):
        print("legal_holds.py runs for every tenant only with import-file or list. A claim id names a different claim "
              "in each tenant: place and release a hold with TENANT_ID set to the tenant you mean.", file=sys.stderr)
        return 2
    script, first_failure = ROOT / "scripts" / Path(arguments[0]).name, 0
    for tenant_id in get_settings().tenant_ids:
        print(f"== {tenant_id}", flush=True)
        code = subprocess.run([sys.executable, str(script), *arguments[1:]],
                              env={**os.environ, "TENANT_ID": tenant_id}).returncode
        if code:
            print(f"{script.name} failed for {tenant_id} (exit {code})", file=sys.stderr, flush=True)
            first_failure = first_failure or code
    return first_failure


if __name__ == "__main__":
    raise SystemExit(main())
