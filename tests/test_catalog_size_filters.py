from app.services.catalog_attribute_query import (
    facet_value_sort_key,
    filter_group_slug,
    size_filter_value,
)


def test_size_values_keep_existing_unit_normalization_and_numeric_order():
    group = filter_group_slug("Розмір")
    normalized = [
        size_filter_value(group, value)
        for value in ("100 мл", "1000 мл", "125 мл", "0,5 l", "500 мл", "2.5 мл")
    ]
    assert [value[:2] for value in normalized] == [
        ("100-ml", "100 мл"),
        ("1000-ml", "1000 мл"),
        ("125-ml", "125 мл"),
        ("500-ml", "500 мл"),
        ("500-ml", "500 мл"),
        ("2-5-ml", "2.5 мл"),
    ]
    assert sorted(
        ("100 мл", "125 мл", "500 мл", "1000 мл"),
        key=lambda name: facet_value_sort_key(group, name),
    ) == ["100 мл", "125 мл", "500 мл", "1000 мл"]


def test_size_sort_keeps_mass_and_volume_units_separate():
    group = filter_group_slug("Розмір")
    values = ("1000 мл", "50 г", "1000 г", "500 мл")
    assert sorted(values, key=lambda name: facet_value_sort_key(group, name)) == [
        "50 г", "1000 г", "500 мл", "1000 мл",
    ]
    assert size_filter_value(filter_group_slug("Model"), "100 мл") is None
