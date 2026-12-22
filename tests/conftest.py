import os
import sys
import tempfile
from pathlib import Path


_test_directory = tempfile.TemporaryDirectory(prefix='crmhay-tests-')
_test_database_path = Path(_test_directory.name) / 'crm-test.db'
_test_snapshot_path = Path(_test_directory.name) / 'customers-backup.json'

os.environ['DATABASE_URL'] = f'sqlite:///{_test_database_path.as_posix()}'
os.environ['CRM_TEST_DATABASE_PATH'] = str(_test_database_path)
os.environ['CUSTOMER_SNAPSHOT_PATH'] = str(_test_snapshot_path)
os.environ['CRM_SECRET_KEY'] = 'pytest-only-secret-key'
os.environ['CRM_ADMIN_USERNAME'] = 'test_admin'
os.environ['CRM_ADMIN_PASSWORD'] = 'TestAdminPass123!'
os.environ['CRM_ADMIN_RESET_PASSWORD'] = ''
os.environ['FLASK_ENV'] = 'testing'
os.environ['CRM_ENABLE_LOCAL_FACEBOOK_SCHEDULER'] = '0'
os.environ['FACEBOOK_FETCH_PROFILE'] = 'false'
os.environ.pop('KOYEB', None)
os.environ.pop('RENDER', None)
os.environ.pop('REDIS_URL', None)
os.environ.pop('CELERY_BROKER_URL', None)


def pytest_sessionfinish(session, exitstatus):
    app_module = sys.modules.get('app')
    if app_module is not None:
        with app_module.app.app_context():
            app_module.db.session.remove()
            app_module.db.engine.dispose()
    _test_directory.cleanup()
