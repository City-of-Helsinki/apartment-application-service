import type { APIRequestContext, Locator, Page } from '@playwright/test';
import { test, expect } from '../utils';
import {
  CUSTOMER_PASSWORD,
  CustomerScenario,
  apartmentNid,
  customerScenario,
  loginAsCustomer,
  projectNid,
} from '../hitas-reservation/scenarios';

// ASU-1962: the application form asks for the whole personal identity code
// (HETU) in one field instead of a date of birth and the last characters.
// The value is validated in the browser and on the server and split into the
// existing date_of_birth + personal_id storage on save.
//
// Customers come from e2e/fixtures/drupal/customers.json (hetu_*); the forms
// are for project "hitas_open" (application period ongoing).

type ApplicantSlot = 'main_applicant' | 'applicant';

// Finnish UI texts (English source strings in parentheses):
// - "Henkilötunnus" (Personal identity code): field label.
// - format error ("The personal identity code is in the wrong format. Enter
//   the whole personal identity code, for example 110492-919P.").
// - checksum error ("The check character of the personal identity code does
//   not match. Check the personal identity code.").
const HETU_LABEL = /Henkilötunnus/;
const FORMAT_ERROR = 'Henkilötunnus on väärässä muodossa. Anna koko henkilötunnus, esimerkiksi 110492-919P.';
const CHECKSUM_ERROR = 'Henkilötunnuksen tarkistusmerkki ei täsmää. Tarkista henkilötunnus.';

// Valid codes with each century marker family (classic, 2023 additions).
const VALID_HETUS = ['010180-1265', '030405A140Y', '010100Y123D', '010105B2316'];

const INVALID_HETUS: { name: string; value: string; error: string }[] = [
  { name: 'missing century marker', value: '0101801265', error: FORMAT_ERROR },
  { name: 'only the last characters', value: '-1265', error: FORMAT_ERROR },
  { name: 'unknown century marker', value: '010180G1265', error: FORMAT_ERROR },
  { name: 'non-existent date', value: '310280-1265', error: FORMAT_ERROR },
  { name: 'wrong check character', value: '010180-1266', error: CHECKSUM_ERROR },
];

// Valid code for the additional applicant while testing the main one.
const CO_APPLICANT_HETU = '150292-118U';

/**
 * Locate the HETU input of an applicant.
 *
 * @param page - Page with the application form.
 * @param slot - Main or additional applicant.
 * @returns The input locator.
 */
function hetuInput(page: Page, slot: ApplicantSlot): Locator {
  return page.locator(`input[name="${slot}[0][national_identification_number]"]`);
}

/**
 * Locate the Drupal form item wrapping an input.
 *
 * @param input - Form input.
 * @returns The closest js-form-item ancestor.
 */
function formItem(input: Locator): Locator {
  return input.locator('xpath=ancestor::div[contains(concat(" ", @class, " "), " js-form-item ")][1]');
}

/**
 * Log in and open the application form for project "hitas_open".
 *
 * @param page - Playwright page.
 * @param request - API request context for node id lookups.
 * @param customer - Customer to log in as.
 */
async function openForm(page: Page, request: APIRequestContext, customer: CustomerScenario): Promise<void> {
  const project = await projectNid(request, 'hitas_open');
  const apartment = await apartmentNid(request, 'hitas-open-d2');
  await loginAsCustomer(page, customer);
  await page.goto(`/fi/application/add/hitas/${project}?apartment=${apartment}`);
  await expect(page.locator('[name="submit-application"]')).toBeVisible();
  // The apartment list UI is built client side over a hidden select.
  await page
    .locator('select[name="apartment[0][id]"]')
    .selectOption(String(apartment), { force: true, timeout: 5_000 });
}

/**
 * Fill every field of an applicant except the HETU.
 *
 * @param page - Page with the application form.
 * @param slot - Main or additional applicant.
 */
async function fillApplicantContact(page: Page, slot: ApplicantSlot): Promise<void> {
  const values: Record<string, string> = {
    first_name: 'E2e',
    last_name: slot === 'main_applicant' ? 'Paahakija' : 'Lisahakija',
    address: 'E2E-katu 1',
    postal_code: '00100',
    city: 'Helsinki',
    phone: '0400000000',
    email: `${slot}@e2e.invalid`,
  };
  for (const [field, value] of Object.entries(values)) {
    await page.locator(`input[name="${slot}[0][${field}]"]`).fill(value);
  }
}

/**
 * Show the additional applicant fields.
 *
 * @param page - Page with the application form.
 */
async function enableAdditionalApplicant(page: Page): Promise<void> {
  await page.locator('input[name="applicant[0][has_additional_applicant]"]').check({ force: true });
  await expect(hetuInput(page, 'applicant')).toBeVisible();
}

/**
 * Fill everything needed for a submittable form, HETUs included.
 *
 * @param page - Page with the application form.
 * @param mainHetu - Main applicant HETU.
 * @param coApplicantHetu - Additional applicant HETU, or null for none.
 */
async function fillForm(page: Page, mainHetu: string, coApplicantHetu: string | null): Promise<void> {
  await fillApplicantContact(page, 'main_applicant');
  await hetuInput(page, 'main_applicant').fill(mainHetu);
  if (coApplicantHetu !== null) {
    await enableAdditionalApplicant(page);
    await fillApplicantContact(page, 'applicant');
    await hetuInput(page, 'applicant').fill(coApplicantHetu);
  }
  // A forced coordinate click can land on the expanded applicant section, so
  // the checkboxes are clicked directly.
  for (const name of ['field_agreement_policy[value]', 'field_data_agreement_policy[value]']) {
    const checkbox = page.locator(`input[name="${name}"]`);
    if (!(await checkbox.isChecked())) {
      await checkbox.dispatchEvent('click');
    }
    await expect(checkbox).toBeChecked();
  }
}

/**
 * Post the form as the "send application" button would, skipping all
 * browser-side validation (submit handlers and HTML constraints).
 *
 * @param page - Page with the application form.
 */
async function submitBypassingBrowserValidation(page: Page): Promise<void> {
  await Promise.all([
    page.waitForEvent('load'),
    page.locator('[name="submit-application"]').evaluate((button: HTMLInputElement) => {
      const form = button.form as HTMLFormElement;
      // form.submit() sends no button value; Drupal needs it to pick the
      // triggering element.
      const trigger = document.createElement('input');
      trigger.type = 'hidden';
      trigger.name = button.name;
      trigger.value = button.value;
      form.appendChild(trigger);
      HTMLFormElement.prototype.submit.call(form);
    }),
  ]);
}

test.describe('ASU-1962: one HETU field per applicant', () => {
  test.skip(!CUSTOMER_PASSWORD, 'E2E_CUSTOMER_PASSWORD not set — run via run-e2e.sh');

  test('the main and additional applicant each have one labelled HETU field', async ({ page, request }) => {
    await openForm(page, request, customerScenario('hetu_form'));
    await enableAdditionalApplicant(page);

    for (const slot of ['main_applicant', 'applicant'] as const) {
      await expect(hetuInput(page, slot)).toBeVisible();
      await expect(hetuInput(page, slot)).toHaveAccessibleName(HETU_LABEL);
      await expect(hetuInput(page, slot)).toBeEditable();
      // The separate date of birth and last characters inputs are gone.
      await expect(page.locator(`input[name="${slot}[0][date_of_birth]"]`)).toBeHidden();
      await expect(page.locator(`input[name="${slot}[0][personal_id]"]`)).toBeHidden();
    }
  });
});

test.describe('ASU-1962: HETU validation in the browser', () => {
  test.skip(!CUSTOMER_PASSWORD, 'E2E_CUSTOMER_PASSWORD not set — run via run-e2e.sh');

  for (const slot of ['main_applicant', 'applicant'] as const) {
    for (const invalid of INVALID_HETUS) {
      test(`${slot}: ${invalid.name} is reported and blocks sending`, async ({ page, request }) => {
        await openForm(page, request, customerScenario('hetu_form'));
        if (slot === 'main_applicant') {
          await fillForm(page, invalid.value, null);
        }
        else {
          await fillForm(page, customerScenario('hetu_form').national_identification_number, invalid.value);
        }
        const input = hetuInput(page, slot);
        await input.blur();

        await expect(formItem(input)).toContainText(invalid.error);
        await expect(input).toHaveAttribute('aria-invalid', 'true');

        const posts: string[] = [];
        page.on('request', (r) => {
          if (r.method() === 'POST') {
            posts.push(r.url());
          }
        });
        const formUrl = page.url();
        await page.locator('[name="submit-application"]').click();
        await page.waitForLoadState('networkidle');
        expect(posts).toEqual([]);
        expect(page.url()).toBe(formUrl);
        await expect(formItem(input)).toContainText(invalid.error);
      });
    }
  }

  test('valid codes with every century marker are accepted', async ({ page, request }) => {
    await openForm(page, request, customerScenario('hetu_form'));
    await enableAdditionalApplicant(page);

    for (const slot of ['main_applicant', 'applicant'] as const) {
      const input = hetuInput(page, slot);
      for (const hetu of VALID_HETUS) {
        await input.fill(hetu);
        await input.blur();
        await expect(input).not.toHaveAttribute('aria-invalid', 'true');
        await expect(formItem(input)).not.toContainText(FORMAT_ERROR);
        await expect(formItem(input)).not.toContainText(CHECKSUM_ERROR);
      }
    }
  });

  test('an error clears once the code is corrected', async ({ page, request }) => {
    await openForm(page, request, customerScenario('hetu_form'));
    const input = hetuInput(page, 'main_applicant');

    await input.fill('010180-1266');
    await input.blur();
    await expect(formItem(input)).toContainText(CHECKSUM_ERROR);

    await input.fill('010180-1265');
    await input.blur();
    await expect(formItem(input)).not.toContainText(CHECKSUM_ERROR);
    await expect(input).not.toHaveAttribute('aria-invalid', 'true');
  });
});

test.describe('ASU-1962: HETU validation on the server', () => {
  test.skip(!CUSTOMER_PASSWORD, 'E2E_CUSTOMER_PASSWORD not set — run via run-e2e.sh');

  for (const invalid of INVALID_HETUS) {
    test(`main applicant: ${invalid.name} is rejected`, async ({ page, request }) => {
      await openForm(page, request, customerScenario('hetu_form'));
      await fillForm(page, invalid.value, null);

      await submitBypassingBrowserValidation(page);

      await expect(page.getByText(invalid.error).first()).toBeVisible();
      await expect(hetuInput(page, 'main_applicant')).toHaveAttribute('aria-invalid', 'true');
      await expect(page).not.toHaveURL(/\/user\/applications/);
    });
  }

  test('additional applicant: a wrong check character is rejected on that applicant', async ({ page, request }) => {
    const customer = customerScenario('hetu_form');
    await openForm(page, request, customer);
    await fillForm(page, customer.national_identification_number, '150292-118V');

    await submitBypassingBrowserValidation(page);

    await expect(page.getByText(CHECKSUM_ERROR).first()).toBeVisible();
    await expect(hetuInput(page, 'applicant')).toHaveAttribute('aria-invalid', 'true');
    await expect(hetuInput(page, 'main_applicant')).not.toHaveAttribute('aria-invalid', 'true');
    await expect(page).not.toHaveURL(/\/user\/applications/);
  });

  test('a rejected submission keeps the entered code in the field', async ({ page, request }) => {
    const customer = customerScenario('hetu_form');
    await openForm(page, request, customer);
    await fillForm(page, customer.national_identification_number, '150292-118V');

    await submitBypassingBrowserValidation(page);

    await expect(hetuInput(page, 'main_applicant')).toHaveValue(customer.national_identification_number);
    await expect(hetuInput(page, 'applicant')).toHaveValue('150292-118V');
  });
});

test.describe('ASU-1962: HETU of existing applications', () => {
  test.skip(!CUSTOMER_PASSWORD, 'E2E_CUSTOMER_PASSWORD not set — run via run-e2e.sh');

  test('a stored date of birth and last characters are shown as one HETU', async ({ page, request }) => {
    // Draft stored in the split format: main 1980-01-01 + "-1287",
    // additional 2005-04-03 + "A140Y".
    const project = await projectNid(request, 'hitas_open');
    await loginAsCustomer(page, customerScenario('hetu_existing_draft'));

    await page.goto(`/fi/application/add/hitas/${project}`);
    await expect(page).toHaveURL(/\/application\/\d+\/edit/);

    await expect(hetuInput(page, 'main_applicant')).toHaveValue('010180-1287');
    await expect(hetuInput(page, 'applicant')).toHaveValue('030405A140Y');
  });

  test('saving a draft with invalid HETUs keeps the stored ones', async ({ page, request }) => {
    // Draft saving skips validation; invalid input must not wipe the stored
    // main 1980-01-01 + "-1298" and additional 2005-04-03 + "A140Y".
    const customer = customerScenario('hetu_invalid_draft');
    const project = await projectNid(request, 'hitas_open');
    await loginAsCustomer(page, customer);

    await page.goto(`/fi/application/add/hitas/${project}`);
    await expect(page).toHaveURL(/\/application\/\d+\/edit/);
    await hetuInput(page, 'main_applicant').fill('010180-1299');
    await hetuInput(page, 'applicant').fill('0304051');

    await page.locator('[name="submit-draft"]').click();
    await page.waitForLoadState('domcontentloaded');
    await expect(page).not.toHaveURL(/\/edit/);
    // The user is told the typed codes were not saved.
    await expect(page.getByText('Henkilötunnusta ei tallennettu, koska se on virheellinen.', { exact: false }).first()).toBeVisible();

    await page.goto(`/fi/application/add/hitas/${project}`);
    await expect(page).toHaveURL(/\/application\/\d+\/edit/);
    await expect(hetuInput(page, 'main_applicant')).toHaveValue(customer.national_identification_number);
    await expect(hetuInput(page, 'applicant')).toHaveValue('030405A140Y');
  });

  test('HETUs saved in a draft are shown again when the draft is reopened', async ({ page, request }) => {
    const customer = customerScenario('hetu_draft');
    const project = await projectNid(request, 'hitas_open');
    await openForm(page, request, customer);
    // Lower case check character must be accepted and stored upper case.
    await fillForm(page, customer.national_identification_number, CO_APPLICANT_HETU.toLowerCase());

    await page.locator('[name="submit-draft"]').click();
    await page.waitForLoadState('domcontentloaded');
    await expect(page).not.toHaveURL(/\/application\/add\//);

    await page.goto(`/fi/application/add/hitas/${project}`);
    await expect(page).toHaveURL(/\/application\/\d+\/edit/);
    await expect(hetuInput(page, 'main_applicant')).toHaveValue(customer.national_identification_number);
    await expect(hetuInput(page, 'applicant')).toHaveValue(CO_APPLICANT_HETU);
  });
});
