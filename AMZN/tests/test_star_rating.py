"""Offline Amazon.de PDP star rating tests."""
import sys
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

from lxml import html

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import selectors


class Element:
    def __init__(self, node):
        self.node = node

    @property
    def text(self):
        return self.node.text_content()

    def get_attribute(self, name):
        return self.text if name in ('textContent', 'innerText') else self.node.get(name)

    def find_elements(self, by, xpath):
        return [Element(node) for node in self.node.xpath(xpath)]


class Driver(Element):
    def __init__(self, markup):
        super().__init__(html.fromstring(markup))
        self.page_source = markup


class StarRatingTests(unittest.TestCase):
    def test_detail_uses_top_product_rating_and_preserves_fallback(self):
        current = {'star_rating': {'xpath': '//*[@data-hook="rating-out-of-text"]', 'fallback': None}}
        for product in ('TV', 'REF'):
            for markup, expected in (
                ('<div id="averageCustomerReviews"><span id="acrPopover" title="4,1 von 5 Sternen"><span class="a-size-small a-color-base">4,1</span></span></div>', '4.1'),
                ('<div data-hook="rating-out-of-text">3,7 von 5 Sternen</div>', '3.7'),
                ('<div><span id="acrPopover" title="4,8 von 5 Sternen"></span></div>', None),
                ('<div id="averageCustomerReviews"><span id="acrPopover" title="8,1 von 5 Sternen"></span></div>', None),
            ):
                with self.subTest(product=product, expected=expected):
                    result = selectors.extract_detail(Driver(markup), current, product=product)
                    self.assertEqual(result.get('star_rating'), expected)

    def test_partial_reviews_retry_and_keep_best_snapshot(self):
        field = 'detailed_review_content'
        driver = Driver('<div/>')
        driver.execute_script = Mock()
        with patch.object(selectors, 'scroll_to_bottom'), patch.object(selectors.time, 'sleep'), \
             patch.object(selectors, 'extract_multi') as read:
            for later, expected in (([], 1), (list('123456789'), 8)):
                read.side_effect = [['Great tv'], [], later]
                result = selectors.extract_detail(driver, {field: {'xpath': '//p'}})
                self.assertEqual(len(result[field].split('|||')), expected)
                self.assertEqual(read.call_args.kwargs['limit'], 8)

    def test_no_reviews_sentinel_is_preserved(self):
        current = {'star_rating': {'xpath': '//*[@data-hook="rating-out-of-text"]'},
                   'count_of_star_ratings': {'xpath': '//*[@id="acrCustomerReviewText"]'}}
        result = selectors.extract_detail(Driver('<div>Keine Kundenrezensionen</div>'), current)
        self.assertEqual((result['star_rating'], result['count_of_star_ratings']), ('No customer reviews', '0'))


if __name__ == '__main__':
    unittest.main()
