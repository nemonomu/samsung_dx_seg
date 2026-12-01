from pathlib import Path
from types import SimpleNamespace
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import detail, merge_insert, selectors, siel_logging


class Element:
    def __init__(self, text, shown=True):
        self.text, self.shown = text, shown
    def is_displayed(self):
        return self.shown
    def get_attribute(self, name):
        return None


class Driver:
    def __init__(self, *, review='', html='<html>valid</html>', identity=True, shown=True, rating=None, count=None):
        self.current_url = 'https://www.amazon.de/dp/B0002DES3K'
        self.page_source = html
        self.review, self.identity, self.shown, self.rating, self.count = review, identity, shown, rating, count
    def find_elements(self, by, selector):
        if selector == '#productTitle, #cm_cr-product_info [data-hook="product-link"]':
            return [Element('Haier refrigerator')] if self.identity else []
        if selector == '#reviewsMedley, #reviewsMedley_feature_div, #customerReviews, #cm_cr-review_list, #acrCustomerReviewText':
            return [Element(self.review, self.shown)] if self.review else []
        if selector == 'rating' and self.rating is not None:
            return [Element(self.rating)]
        if selector == 'count' and self.count is not None:
            return [Element(self.count)]
        return []


SELECTORS = {'star_rating':{'xpath':'rating'}, 'count_of_star_ratings':{'xpath':'count'}}


def test_exact_sentinel_and_existing_numeric_values():
    for raw, expected in [('No customer reviews','0'),(' No  customer\nreviews ','0'),
                          ('4.2 out of 5','4.2'),('4,2 von 5','4.2'),('5','5'),('0','0'),
                          ('',None),(None,None),('CAPTCHA',None)]:
        assert siel_logging.parse_star_rating(raw) == expected


def test_confirmed_no_reviews_for_both_products_and_languages():
    for product in ('TV','REF'):
        for text in ('No ratings yet','Noch keine Bewertungen'):
            row=selectors.extract_detail(Driver(review=text), SELECTORS, product=product)
            assert row['star_rating'] == '0' and row['count_of_star_ratings'] == '0'
            merged=merge_insert.make_row(SimpleNamespace(PRODUCT=product), {'stage':'main','asin':'B0002DES3K'}, None,
                                         {'stage':'detail','asin':'B0002DES3K', **row})
            assert merge_insert._db_value(merged['star_rating'], 'star_rating') == '0'


def test_blocked_blank_hidden_and_missing_selector_never_synthesize_zero():
    cases = [Driver(review='No customer reviews', html='/errors/validateCaptcha'),
             Driver(review='No customer reviews', identity=False), Driver(review='No customer reviews', shown=False),
             Driver(review='', html=''), Driver(review='10 Kundenrezensionen'), Driver(review='100 Kundenrezensionen'),
             Driver(review='There are 0 customer reviews.'),
             Driver(review='Review: No customer reviews were helpful'),
             Driver(review='No customer reviews', rating='No customer reviews', count='1 rating')]
    for driver in cases:
        row=selectors.extract_detail(driver, SELECTORS, product='TV')
        assert row.get('star_rating') != '0'
    assert selectors.extract_detail(Driver(review='No customer reviews'), {}, product='REF').get('star_rating') is None


def test_transport_failure_zero_is_discarded_without_clearing_other_values():
    for response in ({'status':429,'error':'amazon_interstitial'}, {'status':None,'error':'timeout'}, {'status':503}):
        row={'star_rating':'0','sku':'existing'}
        assert detail._discard_untrusted_zero(row,response) == {'sku':'existing'}
    assert detail._discard_untrusted_zero({'star_rating':'0'}, {'status':200,'error':None}) == {'star_rating':'0'}
    assert detail._discard_untrusted_zero({'star_rating':'4.2'}, {'status':429}) == {'star_rating':'4.2'}


def test_review_redirect_to_other_product_does_not_create_zero():
    row={'star_rating':'0'}
    response={'status':200,'error':None,'url':'https://www.amazon.de/product-reviews/B0002DES3K/'}
    assert detail._discard_untrusted_zero(row,response,'B0002DES3K')['star_rating'] == '0'
    row={'star_rating':'0'}
    assert detail._discard_untrusted_zero(row,response,'B0HCVMK94D').get('star_rating') is None


def test_existing_numeric_ratings_pass_through_actual_output_for_both_products():
    for product in ('TV','REF'):
        for raw, expected in [('4.2','4.2'),('4,2 von 5','4.2'),('5','5'),('0','0')]:
            parsed=selectors.extract_detail(Driver(rating=raw, count='10 ratings'), SELECTORS, product=product)
            merged=merge_insert.make_row(SimpleNamespace(PRODUCT=product), {'stage':'main','asin':'B0002DES3K'}, None,
                                         {'stage':'detail','asin':'B0002DES3K', **parsed})
            assert merge_insert._db_value(merged['star_rating'],'star_rating') == expected


def test_review_zero_does_not_override_positive_rating_and_zero_count_is_handled():
    row = selectors.extract_detail(Driver(review='There are 0 customer reviews.', rating='5', count='1 rating'), SELECTORS)
    assert row['star_rating'] == '5' and row['count_of_star_ratings'] == '1'
    row = selectors.extract_detail(Driver(review='No ratings yet', count='0'), SELECTORS)
    assert row['star_rating'] == '0' and row['count_of_star_ratings'] == '0'
