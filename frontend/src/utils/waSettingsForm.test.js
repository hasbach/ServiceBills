import { waSettingsPayload, mergeWaMessageFields } from './waSettingsForm';

const loaded = { enabled: true, template_language: 'en', template_payment_paid: 'old', template_bulk_offer: 'offer', deeplink_msg_payment: 'Hi' };

test('unchanged message fields are not sent, so a switched template is not switched back', () => {
    expect(waSettingsPayload({ ...loaded, enabled: false, template_bulk_offer: 'offer2' }, loaded))
        .toEqual({ enabled: false, template_language: 'en', template_bulk_offer: 'offer2' });
});

test('with nothing loaded everything is sent', () => {
    expect(waSettingsPayload(loaded, {})).toEqual(loaded);
});

test('fresh values fill in only what was not edited', () => {
    const form = { ...loaded, template_bulk_offer: 'typing', enabled: false };
    const fresh = { ...loaded, template_payment_paid: 'new', template_bulk_offer: 'offer3', enabled: true };
    expect(mergeWaMessageFields(form, loaded, fresh))
        .toEqual({ ...form, template_payment_paid: 'new' });
});
