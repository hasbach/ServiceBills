// Plain-function tests for collectAutoRefreshOltDevices -- the periodic
// auto-refresh timer's device-selection logic. See NetworkTreeView.js and
// docs/superpowers/specs/2026-09-16-network-tree-periodic-auto-refresh-design.md
// for the full design.
//
// Same AppContext mock as NetworkTreeView.toggleExpansion.test.js -- see
// that file's header comment for why (this project has no
// @testing-library/react, and the real axios package's ESM-only build
// can't be parsed by this project's plain CRA jest config).
jest.mock('../context/AppContext', () => ({
    apiService: {},
    useAppContext: () => ({ setSnackbar: () => {}, user: null }),
}));

import { collectAutoRefreshOltDevices, autoRefreshPeriod } from './NetworkTreeView';

describe('collectAutoRefreshOltDevices', () => {
    it('skips fresh devices and keeps stale or invalid timestamps', () => {
        const now = Date.parse('2026-12-14T12:00:00Z');
        const devices = [
            { id: 1, last_result_at: '2026-12-14 11:59:00' },
            { id: 2, lastLocateAt: '2026-12-14 11:59:00' },
            { id: 3, last_result_at: '2026-12-14 11:40:00' },
            { id: 4, last_result_at: 'invalid' },
        ].map(d => ({ ...d, device_type: 'vsol_olt' }));
        expect(collectAutoRefreshOltDevices(devices, {}, autoRefreshPeriod('agent'), now)
            .map(d => d.id)).toEqual([3, 4]);
    });

    it.each(['direct', 'agent'])('keeps the previous tick’s result eligible in %s mode', (mode) => {
        const now = Date.parse('2026-12-14T12:00:00Z');
        const period = autoRefreshPeriod(mode);
        const previous = new Date(now - period + 20_000).toISOString().slice(0, 19).replace('T', ' ');
        const devices = [
            { id: 1, device_type: 'vsol_olt', last_result_at: previous },
            { id: 2, device_type: 'vsol_olt', last_result_at: '2026-12-14 11:59:00' },
        ];
        expect(collectAutoRefreshOltDevices(devices, {}, period, now)).toEqual([devices[0]]);
    });

    it('uses fifteen minutes for agents and five for direct mode', () => {
        expect(autoRefreshPeriod('agent')).toBe(15 * 60 * 1000);
        expect(autoRefreshPeriod('direct')).toBe(5 * 60 * 1000);
    });

    it('returns [] for an empty tree', () => {
        expect(collectAutoRefreshOltDevices([], {})).toEqual([]);
    });

    it('treats a missing/undefined tree as empty', () => {
        expect(collectAutoRefreshOltDevices(undefined, {})).toEqual([]);
    });

    it('returns an OLT device at the root', () => {
        const olt = { id: 1, device_type: 'vsol_olt', children: [] };
        expect(collectAutoRefreshOltDevices([olt], {})).toEqual([olt]);
    });

    it('excludes a non-OLT device', () => {
        const ccr = { id: 2, device_type: 'mikrotik_ccr', children: [] };
        expect(collectAutoRefreshOltDevices([ccr], {})).toEqual([]);
    });

    it('excludes an OLT device currently mid-refresh', () => {
        const olt = { id: 1, device_type: 'vsol_olt', children: [] };
        expect(collectAutoRefreshOltDevices([olt], { 1: true })).toEqual([]);
    });

    it('finds an OLT nested under a non-OLT root', () => {
        const olt = { id: 3, device_type: 'vsol_olt', children: [] };
        const ccr = { id: 2, device_type: 'mikrotik_ccr', children: [olt] };
        expect(collectAutoRefreshOltDevices([ccr], {})).toEqual([olt]);
    });

    it('collects OLTs across multiple root trees', () => {
        const oltA = { id: 1, device_type: 'vsol_olt', children: [] };
        const oltB = { id: 2, device_type: 'vsol_olt', children: [] };
        expect(collectAutoRefreshOltDevices([oltA, oltB], {})).toEqual([oltA, oltB]);
    });

    it('treats a missing/undefined refreshingIds as empty', () => {
        const olt = { id: 1, device_type: 'vsol_olt', children: [] };
        expect(collectAutoRefreshOltDevices([olt], undefined)).toEqual([olt]);
    });
});
