import { test, expect } from '../utils';
import {
  CUSTOMER_PASSWORD,
  baselineApartment,
  customerScenario,
  loginAsCustomer,
} from '../hitas-reservation/scenarios';

// ASU-1886: accepting an offer on /user/applications must show the offer as
// accepted without a manual reload. Customer "hitas_open_offered" has a
// pending offer on apartment D3 (seeded by e2e/seed_customer_scenarios.py).
//
// Finnish UI texts (asu_application/translations/fi.po):
const SHOW_DETAILS_TEXT = 'Näytä tarjouksen tiedot';
const ACCEPT_TEXT = 'Hyväksy tarjous';
const PENDING_LABEL = 'voimassa';
const ACCEPTED_LABEL = 'hyväksytty';
const ACCEPTED_CONFIRMATION = 'Olet hyväksynyt tämän tarjouksen.';
// The offers table and the accept call each wait on Django round trips.
const OFFERS_LOAD_TIMEOUT = 45_000;

test.describe('ASU-1886: accepting an offer updates the offers table', () => {
  test.skip(!CUSTOMER_PASSWORD, 'E2E_CUSTOMER_PASSWORD not set — run via run-e2e.sh');
  // Accepting is not repeatable; a retry would start from an accepted offer.
  test.describe.configure({ retries: 0 });

  test('the offer is shown as accepted right after "Hyväksy tarjous"', async ({ page }) => {
    // /user/applications and its offers table query Django; slow on the e2e stack.
    test.setTimeout(180_000);
    const apartmentUuid = baselineApartment('hitas-open-d3').uuid;
    await loginAsCustomer(page, customerScenario('hitas_open_offered'));
    await page.goto('/fi/user/applications', { waitUntil: 'domcontentloaded' });

    const offerRow = page.locator(
      `#application-offers-table tr.offer-row[data-apartment-uuid="${apartmentUuid}"]`,
    );
    const offerStatus = offerRow.locator('.offer-status');
    await expect(offerStatus).toHaveText(PENDING_LABEL, { timeout: OFFERS_LOAD_TIMEOUT });

    await offerRow.getByRole('button', { name: SHOW_DETAILS_TEXT }).click();
    const offerId = await offerRow.getAttribute('data-offer-id');
    const detailsRow = page.locator(`#application-offers-table tr.offer-details-row[data-offer-id="${offerId}"]`);
    const acceptButton = detailsRow.getByRole('button', { name: ACCEPT_TEXT });
    await expect(acceptButton).toBeVisible();

    page.once('dialog', (dialog) => dialog.accept());
    const [response] = await Promise.all([
      page.waitForResponse(
        (r) => r.url().includes(`/user/offer/${offerId}/accept`),
        { timeout: OFFERS_LOAD_TIMEOUT },
      ),
      acceptButton.click(),
    ]);
    expect(response.status()).toBe(200);
    expect((await response.json()).success).toBe(true);

    // Without reloading.
    await expect(page.locator('#application-offers-confirmation')).toHaveText(ACCEPTED_CONFIRMATION);
    await expect(offerStatus).toHaveText(ACCEPTED_LABEL);
    await expect(page.locator('#application-offers-table').getByRole('button', { name: ACCEPT_TEXT })).toHaveCount(0);

    // The accepted state must also come back from the backend.
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(offerStatus).toHaveText(ACCEPTED_LABEL, { timeout: OFFERS_LOAD_TIMEOUT });
    await expect(page.locator('#application-offers-table').getByRole('button', { name: ACCEPT_TEXT })).toHaveCount(0);
  });
});
