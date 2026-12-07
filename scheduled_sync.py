"""Entry point used by scheduled runners to refresh Facebook customers."""
import os

os.environ['CRM_SKIP_SYNC_RECOVERY'] = '1'

from app import init_db, run_scheduled_facebook_sync


def main():
    init_db()
    run_scheduled_facebook_sync()


if __name__ == '__main__':
    main()
