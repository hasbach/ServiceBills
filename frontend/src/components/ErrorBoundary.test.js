import React from 'react';
import { render, screen } from '@testing-library/react';
import ErrorBoundary from './ErrorBoundary';

let reload;

class TestBoundary extends ErrorBoundary {
    handleReload = () => reload();
}

function BrokenView({ error }) {
    throw error;
}

function renderFailure(error) {
    return render(<TestBoundary><BrokenView error={error} /></TestBoundary>);
}

beforeEach(() => {
    reload = jest.fn();
    jest.spyOn(console, 'error').mockImplementation(() => {});
    window.sessionStorage.clear();
});

afterEach(() => {
    jest.restoreAllMocks();
    window.sessionStorage.clear();
});

test.each([
    { name: 'ChunkLoadError' },
    { code: 'CSS_CHUNK_LOAD_FAILED' },
])('reloads only once per tab after a chunk failure (%j)', (details) => {
    const error = Object.assign(new Error('Chunk unavailable'), details);
    const first = renderFailure(error);
    expect(reload).toHaveBeenCalledTimes(1);
    first.unmount();

    renderFailure(error);
    expect(reload).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: 'Reload Page' })).toBeInTheDocument();
});

test('keeps manual recovery for a rendering error', () => {
    renderFailure(new Error('Render failed'));
    expect(reload).not.toHaveBeenCalled();
    expect(screen.getByText('Render failed')).toBeInTheDocument();
});

test('keeps manual recovery when session storage is unavailable', () => {
    jest.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
        throw new Error('Storage unavailable');
    });

    renderFailure(Object.assign(new Error('Chunk unavailable'), { name: 'ChunkLoadError' }));
    expect(reload).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Reload Page' })).toBeInTheDocument();
});
