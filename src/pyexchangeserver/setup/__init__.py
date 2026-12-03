"""First run: the setup wizard.

Setup mode runs only when ``PYEXCHANGE_SETUP_PORT`` is set, the database has no users and
``setup_complete`` is unset (:func:`pyexchangeserver.setup.state.setup_wanted`). ``__main__`` then
starts only :func:`pyexchangeserver.setup.runner.run_setup`: no SMTP, EAS, EWS or webmail.
"""
