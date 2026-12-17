"""Restrict PR checks only for a single known module. Default to the full gate."""
import os
from pathlib import Path
import subprocess
import sys

MODULES = {
    'blog': ({'app/api/v1/routes/blog.py', 'app/api/v1/routes/blog_editorial.py',
              'app/services/blog.py'}, ['test_blog*.py']),
    'statistics': ({'app/api/v1/routes/statistics.py', 'app/services/admin_dashboard_statistics.py'},
                   ['test_statistics*.py', 'test_admin_dashboard_statistics.py', 'test_monthly_discounts.py']),
    'catalog': ({'app/services/catalog_summary.py', 'app/services/catalog_page_cache.py',
                 'app/services/catalog_attribute_query.py'},
                ['test_catalog_*.py', 'test_product_shop_price.py', 'test_product_ingredients.py',
                 'test_product_recommendations_integration.py', 'test_unified_catalog_http_integration.py',
                 'test_public_product_stock_filter.py', 'test_shop_sale_filter_integration.py',
                 'test_shop_ecommerce.py', 'test_shop_promotions.py', 'test_shop_checkout_http_integration.py']),
}


def git(*args):
    return subprocess.check_output(['git', *args], text=True).rstrip('\n')


def scope(base):
    if not base:
        return 'full'
    try:
        if git('rev-parse', 'HEAD^1') != base:
            return 'full'
        diff = git('diff', '--name-status', '--no-renames', '-z', base, 'HEAD').split('\0')
    except subprocess.CalledProcessError:
        return 'full'
    if not diff[0] or set(diff[:-1:2]) - {'M', 'A'}:
        return 'full'
    for name, (sources, patterns) in MODULES.items():
        module_tests = {str(path) for pattern in patterns for path in Path('tests').glob(pattern)}
        if set(diff[1::2]) <= sources | module_tests:
            return name
    return 'full'


def paths(name):
    if name != 'full':
        patterns = MODULES[name][1]
    else:
        patterns = ['test_booking*.py', 'test_waitlist*.py',
                    *(pattern for _, tests in MODULES.values() for pattern in tests)]
    files = set()
    for pattern in patterns:
        matches = list(Path('tests').glob(pattern))
        if not matches:
            raise ValueError(f'Missing tests for {pattern}')
        files.update(map(str, matches))
    if name == 'full':
        files.update(REQUIRED)
    return sorted(files)


REQUIRED = {
    'tests/test_product_image_source_containment.py',
    'tests/test_inventory_receipt_changes_integration.py',
    'tests/test_inventory.py',
    'tests/test_inventory_integration.py',
    'tests/test_mobile_inventory.py',
    'tests/test_stock_owner_policy_integration.py',
    'tests/test_account_sessions_integration.py',
    'tests/test_account_sessions_migration.py',
    'tests/test_auth.py',
    'tests/test_shop_ingress_limits_integration.py',
    'tests/test_monobank_invoice_create_contract.py',
    'tests/test_monobank_provider_contract.py',
    'tests/test_monobank_inspection_contract.py',
    'tests/test_shop_online_payment_integration.py',
    'tests/test_shop_online_payment_actions_integration.py',
    'tests/test_shop_online_admin_cancel_integration.py',
    'tests/test_order_owner_archive_integration.py',
    'tests/test_order_archive_late_payment_integration.py',
    'tests/test_order_owner_archive_release_integration.py',
    'tests/test_shop_online_payment_authenticated_http.py',
    'tests/test_shop_payment_failure_integration.py',
    'tests/test_shop_release_recovery_integration.py',
    'tests/test_shop_payment_resume_integration.py',
    'tests/test_shop_mono_checkbox_integration.py',
    'tests/test_monobank_fiscal_checks_contract.py',
    'tests/test_shop_online_payment_channel.py',
    'tests/test_shop_online_cod_coexistence.py',
    'tests/test_catalog_assembly_http_integration.py',
    'tests/test_catalog_stock_order.py',
    'tests/test_catalog_size_filters.py',
    'tests/test_catalog_visibility.py',
    'tests/test_shop_checkout_gate.py',
    'tests/test_shop_checkout_pilot.py',
    'tests/test_pos_quick_checkout.py',
    'tests/test_pos_quick_http_integration.py',
    'tests/test_master_mono_integration.py',
    'tests/test_master_mono_live_integration.py',
    'tests/test_master_mono_expired_close.py',
    'tests/test_master_sales_integration.py',
    'tests/test_mono_checkbox_poll_integration.py',
    'tests/test_local_sales_integration.py',
}


if __name__ == '__main__':
    if sys.argv[1] == 'select':
        print('scope=' + scope(os.environ.get('BASE_SHA')))
    elif sys.argv[1] == 'build':
        verified = os.environ.get('VERIFIED_SCOPE')
        covered = set(paths(verified)) if verified in ('full', *MODULES) else set()
        remaining = [path for path in sys.argv[2:] if path not in covered]
        if not remaining:
            sys.exit('Expected independent image checks')
        print(' '.join(remaining))
