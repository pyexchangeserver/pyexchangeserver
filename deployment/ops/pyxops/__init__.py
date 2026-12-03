"""Operations tooling for the live pyexchangeserver box.

Everything here runs from systemd timers or ``deploy.sh`` -- never as part of the mail server. The
package is standard-library only, except :mod:`pyxops.s3`, which imports ``boto3`` lazily so the
monitor, the deploy helpers and the tests need nothing installed. It is installed to
``/usr/local/lib/pyx-ops`` by ``install.sh`` and does not depend on the application checkout (so
a deploy or rollback of the checkout can never take the monitor away). Runbook:
``docs/operations.md``.

The one module that reaches into an application is :mod:`pyxops.rehearsal_worker`: the rehearsal
(``pyxops.rehearsal``, run by hand once before the blob-store deploy) starts it with the Python of
the release it is rehearsing, and its dump imports that release's models, lazily. No timer and no
script of the deploy runs it.
"""
