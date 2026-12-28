import React from 'react';
import { render, screen, fireEvent, waitFor, within, act } from '@testing-library/react';
import MessageTemplates from './MessageTemplates';

const mockApi = {
    fetchWaMessages: jest.fn(), submitWaMessage: jest.fn(), discardWaMessage: jest.fn(),
    saveWaManualMessage: jest.fn(), syncWhatsAppTemplates: jest.fn(), fetchWhatsAppTemplates: jest.fn(),
};
const mockSnackbar = jest.fn();
const mockContext = { apiService: mockApi, setSnackbar: mockSnackbar };
jest.mock('../context/AppContext.js', () => ({ useAppContext: () => mockContext }));

const wording = (body, extra = {}) => ({
    header: '', body, footer: '', buttons: [], unsupported: [], name: 'payment_confirmation', language: 'en',
    category: 'UTILITY', status: 'APPROVED', rejected_reason: null, ...extra,
});
const message = (extra = {}) => ({
    key: 'payment_paid', label: 'Payment received', when: 'When a payment is marked as paid', category: 'UTILITY',
    fixed_order: false, button_variables: [],
    variables: [
        { key: 'customer_name', label: 'Customer name', required: true, example: 'Ali', group: 'customer' },
        { key: 'amount', label: 'Amount', required: true, example: '25.00', group: 'message' },
        { key: 'plan', label: 'Plan', required: false, example: 'Fiber 50', group: 'customer' },
        { key: 'business_phone', label: 'Business phone', required: false, example: '01 234 567', group: 'business', available: true },
        { key: 'business_email', label: 'Business email', required: false, example: '', group: 'business', available: false },
    ],
    default: { header: null, body: 'Dear {customer_name}, we got {amount}. Thanks!', footer: null, buttons: [] },
    current: wording('Hi {customer_name}, paid {amount} ok.'), pending: null, ...extra,
});
const manual = [{
    field: 'deeplink_msg_payment', label: 'Payment received', when: 'The WhatsApp button', default: 'Dear {customer_name}.',
    text: 'Dear {customer_name}.', variables: [{ key: 'customer_name', label: 'Customer name', required: false, example: 'Ali', group: 'customer' }],
}];
const payload = (messages, extra = {}) => ({ data: {
    mode: 'api', language: 'en', can_edit: true, blocked_reason: null, messages, manual, ...extra,
} });

beforeEach(() => {
    Object.values(mockApi).forEach(f => f.mockReset());
    mockSnackbar.mockReset();
    mockApi.syncWhatsAppTemplates.mockResolvedValue({ data: {} });
});

const openEditor = async () => {
    fireEvent.click(await screen.findByRole('button', { name: 'Edit Payment received' }));
    return screen.findByRole('dialog');
};

test('shows the current wording with variables by name, without asking Meta', async () => {
    mockApi.fetchWaMessages.mockResolvedValue(payload([message()]));
    render(<MessageTemplates />);
    expect(await screen.findByText('In use')).toBeInTheDocument();
    const card = screen.getByTestId('message-payment_paid');
    expect(within(card).getByText('Customer name')).toBeInTheDocument();
    expect(card).toHaveTextContent('Hi Customer name, paid Amount ok.');
    expect(mockApi.syncWhatsAppTemplates).not.toHaveBeenCalled();
});

test('sends a new wording and keeps showing the current one', async () => {
    const onChanged = jest.fn();
    const next = message({ pending: wording('Hello {customer_name}, {amount} received.', { status: 'PENDING', name: 'n2' }) });
    mockApi.fetchWaMessages.mockResolvedValue(payload([message()]));
    mockApi.submitWaMessage.mockResolvedValue({ data: { message: next } });
    render(<MessageTemplates onChanged={onChanged} />);
    const dialog = await openEditor();
    const send = within(dialog).getByRole('button', { name: 'Send to Meta' });
    expect(send).toBeDisabled();
    const body = within(dialog).getByLabelText('Message');
    fireEvent.change(body, { target: { value: 'Hello {customer_name}.' } });
    expect(within(dialog).getByText('Missing variable {Amount}')).toBeInTheDocument();
    expect(send).toBeDisabled();
    fireEvent.change(body, { target: { value: 'Hello {customer_name}, {amount} received.' } });
    expect(dialog).toHaveTextContent('Hello Ali, 25.00 received.');
    fireEvent.click(send);
    await waitFor(() => expect(mockApi.submitWaMessage).toHaveBeenCalledWith('payment_paid', {
        language: 'en', header: null, body: 'Hello {customer_name}, {amount} received.', footer: null, buttons: [],
    }));
    const card = screen.getByTestId('message-payment_paid');
    expect(await within(card).findByText('Your new wording')).toBeInTheDocument();
    expect(card).toHaveTextContent('Hi Customer name, paid Amount ok.');
    expect(within(card).getByText(/until Meta approves this one/)).toBeInTheDocument();
    expect(onChanged).toHaveBeenCalled();
});

test('Add variable lists what the app can fill in and puts the pick where the owner was typing', async () => {
    mockApi.fetchWaMessages.mockResolvedValue(payload([message()]));
    mockApi.submitWaMessage.mockResolvedValue({ data: { message: message() } });
    render(<MessageTemplates />);
    const dialog = await openEditor();
    const body = within(dialog).getByLabelText('Message');
    expect(body).toHaveValue('Hi {Customer name}, paid {Amount} ok.');
    const at = 'Hi {Customer name},'.length;
    body.setSelectionRange(at, at);
    fireEvent.select(body);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add variable' }));
    const menu = await screen.findByRole('menu', { name: 'Variables' });
    expect(within(menu).getByText('About the customer')).toBeInTheDocument();
    expect(within(menu).getByText('Your business')).toBeInTheDocument();
    const item = (name) => within(menu).getByText(name).closest('li');
    expect(item('Plan')).toHaveTextContent('For example: Fiber 50');
    expect(item('Amount')).toHaveTextContent('In the text');
    expect(item('Amount')).toHaveAttribute('aria-disabled', 'true');
    expect(item('Business email')).toHaveTextContent('Fill it in under Business Details first');
    expect(item('Business email')).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(item('Plan'));
    expect(body).toHaveValue('Hi {Customer name}, {Plan} paid {Amount} ok.');
    expect(dialog).toHaveTextContent('Hi Ali, Fiber 50 paid 25.00 ok.');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send to Meta' }));
    await waitFor(() => expect(mockApi.submitWaMessage.mock.calls[0][1].body).toBe('Hi {customer_name}, {plan} paid {amount} ok.'));
});

test('deleting a variable removes all of it, and problems are said by name', async () => {
    mockApi.fetchWaMessages.mockResolvedValue(payload([message()]));
    render(<MessageTemplates />);
    const dialog = await openEditor();
    const body = within(dialog).getByLabelText('Message');
    const at = 'Hi {Customer name}, paid {Amount}'.length;
    body.setSelectionRange(at, at);
    fireEvent.keyDown(body, { key: 'Backspace' });
    expect(body).toHaveValue('Hi {Customer name}, paid  ok.');
    expect(within(dialog).getByText('Still needed:')).toBeInTheDocument();
    fireEvent.change(body, { target: { value: 'Hi {Customer name} {Amount}, {Plan ok.' } });
    expect(within(dialog).getByText('Put some words between {Customer name} and {Amount}')).toBeInTheDocument();
    expect(within(dialog).getByText(/Part of a variable was deleted/)).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Send to Meta' })).toBeDisabled();
});

test('tapping a needed variable adds it, and Arabic text is sent as Arabic', async () => {
    mockApi.fetchWaMessages.mockResolvedValue(payload([message()]));
    mockApi.submitWaMessage.mockResolvedValue({ data: { message: message() } });
    render(<MessageTemplates />);
    const dialog = await openEditor();
    const body = within(dialog).getByLabelText('Message');
    expect(body).toHaveAttribute('dir', 'auto');
    fireEvent.change(body, { target: { value: 'مرحبا {customer_name}، وصلنا  شكرا' } });
    body.setSelectionRange(31, 31);
    fireEvent.select(body);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add Amount' }));
    expect(body.value).toContain('{Amount}');
    expect(within(dialog).getByText('Arabic')).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send to Meta' }));
    await waitFor(() => expect(mockApi.submitWaMessage).toHaveBeenCalled());
    expect(mockApi.submitWaMessage.mock.calls[0][1].language).toBe('ar');
});

test('a refusal keeps the dialog and the text', async () => {
    mockApi.fetchWaMessages.mockResolvedValue(payload([message()]));
    mockApi.submitWaMessage.mockRejectedValue({ response: { data: { error: 'Too many templates.' } } });
    render(<MessageTemplates />);
    const dialog = await openEditor();
    fireEvent.change(within(dialog).getByLabelText('Message'), { target: { value: 'Yo {customer_name}, {amount} ok.' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Send to Meta' }));
    expect(await within(dialog).findByText('Too many templates.')).toBeInTheDocument();
    expect(within(dialog).getByLabelText('Message')).toHaveValue('Yo {customer_name}, {amount} ok.');
});

test('a rejected wording shows why, opens for correction and can be dropped', async () => {
    const pending = wording('Bad {customer_name} {amount} text.', { status: 'REJECTED', rejected_reason: 'Add words between them.' });
    mockApi.fetchWaMessages.mockResolvedValue(payload([message({ pending })]));
    mockApi.discardWaMessage.mockResolvedValue({ data: { message: message() } });
    render(<MessageTemplates />);
    expect(await screen.findByText('Add words between them.')).toBeInTheDocument();
    expect(screen.getByText(/Customers still get the current text/)).toBeInTheDocument();
    const dialog = await openEditor();
    expect(within(dialog).getByLabelText('Message')).toHaveValue('Bad {Customer name} {Amount} text.');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: 'Keep the current text' }));
    await waitFor(() => expect(screen.queryByText('Your new wording')).not.toBeInTheDocument());
    expect(mockApi.discardWaMessage).toHaveBeenCalledWith('payment_paid');
});

test('asks Meta on opening and again while a wording is in review', async () => {
    jest.useFakeTimers();
    try {
        const pending = wording('New {customer_name} {amount} text.', { status: 'PENDING' });
        mockApi.fetchWaMessages.mockResolvedValue(payload([message({ pending })]));
        const { unmount } = render(<MessageTemplates />);
        await act(async () => { await jest.advanceTimersByTimeAsync?.(0); });
        await waitFor(() => expect(mockApi.syncWhatsAppTemplates).toHaveBeenCalledTimes(1));
        await act(async () => { jest.advanceTimersByTime(30000); });
        await waitFor(() => expect(mockApi.syncWhatsAppTemplates).toHaveBeenCalledTimes(2));
        unmount();
        jest.advanceTimersByTime(60000);
        expect(mockApi.syncWhatsAppTemplates).toHaveBeenCalledTimes(2);
    } finally {
        jest.useRealTimers();
    }
});

test('warns about parts the editor cannot keep', async () => {
    mockApi.fetchWaMessages.mockResolvedValue(payload([message({ current: wording('Hi {customer_name}, {amount} ok.', { unsupported: ['the picture at the top'] }) })]));
    render(<MessageTemplates />);
    expect(await openEditor()).toHaveTextContent('Your current template also has the picture at the top.');
});

test('hand-sent texts save at once; automatic ones need the connection', async () => {
    mockApi.fetchWaMessages.mockResolvedValue(payload([message({ current: null })],
        { mode: 'deeplink', can_edit: false, blocked_reason: 'Connect WhatsApp first.' }));
    mockApi.saveWaManualMessage.mockResolvedValue({ data: { message: { ...manual[0], text: 'Hey {customer_name}!' } } });
    render(<MessageTemplates />);
    const dialog = await openEditor();
    fireEvent.change(within(dialog).getByLabelText('Message'), { target: { value: 'Hey {balance}!' } });
    expect(within(dialog).getByRole('button', { name: 'Save' })).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText('Message'), { target: { value: 'Hey {customer_name}!' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mockApi.saveWaManualMessage).toHaveBeenCalledWith('deeplink_msg_payment', 'Hey {customer_name}!'));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: 'Sent by the app' }));
    expect(screen.getByText('Connect WhatsApp first.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Edit Payment received' })).toBeDisabled();
    expect(mockApi.syncWhatsAppTemplates).not.toHaveBeenCalled();
});
