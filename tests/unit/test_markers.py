def test_a_test_in_tests_unit_gets_the_unit_marker_without_a_decorator(request):
    assert request.node.get_closest_marker("unit") is not None
