"""Django's native application and database lifecycle for frozen unittest suites.

Application selection uses only imports in the generated tests. Gold tests,
patches, task labels and their results never enter this preparation path.
"""
import ast
import os
from pathlib import Path


def imported_apps(checks=Path('/checks'), workspace=Path('/work')):
    names = set()
    for path in sorted(checks.glob('test*.py')):
        try:
            tree = ast.parse(path.read_text())
        except (SyntaxError, UnicodeError):
            continue
        for node in ast.walk(tree):
            modules = ([node.module] if isinstance(node, ast.ImportFrom) and node.module else
                       [alias.name for alias in node.names] if isinstance(node, ast.Import) else [])
            for module in modules:
                parts = module.split('.')
                if parts[0] == 'tests' and len(parts) > 1:
                    package, relative = '.'.join(parts[:2]), Path('tests') / parts[1]
                elif parts[:2] == ['django', 'contrib'] and len(parts) > 2:
                    package, relative = '.'.join(parts[:3]), Path(*parts[:3])
                else:
                    package, relative = parts[0], Path('tests') / parts[0]
                folder = workspace / relative
                if (folder / 'models.py').is_file() or (folder / 'models/__init__.py').is_file():
                    names.add(package)
    return sorted(names)


class DjangoSuiteRunner:
    def run(self, suite):
        from django.test.runner import DiscoverRunner
        from unittest_probe import Runner

        # Mirror DiscoverRunner.run_tests() with the already loaded frozen
        # suite and the trusted result telemetry used by the independent scorer.
        native = DiscoverRunner(verbosity=0, interactive=False, parallel=1)
        native.test_runner = Runner
        native.setup_test_environment()
        old_config = None
        try:
            databases = native.get_databases(suite)
            serialized = {alias for alias, serialize in databases.items() if serialize}
            old_config = native.setup_databases(aliases=databases, serialized_aliases=serialized)
            native.run_checks(databases)
            return native.run_suite(suite)
        finally:
            if old_config is not None:
                native.teardown_databases(old_config)
            native.teardown_test_environment()


def setup():
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'test_sqlite')
    import runtests
    from django.apps import apps
    from django.conf import settings

    # Reuse this repository version's own base test settings. An unmatched
    # sentinel selects no gold/native test application on behalf of the model.
    runtests.setup_collect_tests(None, None, test_labels=['__repair_generated_only__'])
    selected = imported_apps()
    native_names = [name.removeprefix('tests.') for name in selected]
    aliases = dict(zip(native_names, selected))
    installed = list(settings.INSTALLED_APPS)
    installed_names = {config.name for config in apps.get_app_configs()}
    for name in runtests.get_apps_to_install(native_names):
        name = aliases.get(name, name)
        if name not in installed_names:
            installed.append(name)
            installed_names.add(name)
    settings.INSTALLED_APPS = installed
    apps.set_installed_apps(installed)
    return DjangoSuiteRunner()
