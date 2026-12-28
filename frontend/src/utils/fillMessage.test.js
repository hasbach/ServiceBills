import { fillMessage, money } from './fillMessage';

test('fills every variable, everywhere it appears', () => {
    expect(fillMessage('Hi {customer_name}, ${amount} paid. {plan} at {plan_price}. Bye {customer_name}.',
        { customer_name: 'Ali $& Co', amount: '25.00', plan: 'Gold', plan_price: '$30.00' }))
        .toBe('Hi Ali $& Co, $25.00 paid. Gold at $30.00. Bye Ali $& Co.');
});

test('a missing detail reads as words, an unknown one stays as typed', () => {
    expect(fillMessage('At {customer_address}, {foo}.', { customer_address: '' })).toBe('At not set, {foo}.');
    expect(fillMessage('العنوان {customer_address}.', { customer_address: null })).toBe('العنوان غير محدد.');
});

test('money reads like the automatic messages', () => {
    expect([money(25), money(1500000, 'LBP'), money('12.5', 'EUR')]).toEqual(['$25.00', '1,500,000 LBP', '12.50 EUR']);
});

test('phone numbers stay readable among Arabic words', () => {
    const values = { business_phone: '01 234 567 / 70-123 456' };
    expect(fillMessage('اتصل على {business_phone}.', values)).toBe('اتصل على 01234567 / 70123456.');
    expect(fillMessage('Call {business_phone}.', values)).toBe('Call 01 234 567 / 70-123 456.');
});
