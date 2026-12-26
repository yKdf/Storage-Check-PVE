/* global Ext, Proxmox, gettext */
(function () {
    // Ext JS 7 uses Function.caller in callParent, which cannot see strict-mode methods.

    if (typeof Ext === 'undefined' || !Ext.ClassManager.get('PVE.panel.Config')) {
        return;
    }

    const title = 'Storage Check';
    const settings = [
        { name: 'enabled', label: gettext('Enabled'), type: 'boolean' },
        { name: 'intervalSeconds', label: gettext('Check interval (seconds)'), min: 1, max: 3600 },
        { name: 'stableSeconds', label: gettext('Required stability (seconds)'), min: 0, max: 86400 },
        { name: 'checkTimeout', label: gettext('Check timeout (seconds)'), min: 1, max: 120 },
        { name: 'checkVolumes', label: gettext('Validate volumes'), type: 'boolean' },
        { name: 'requireQuorum', label: gettext('Require cluster quorum'), type: 'boolean' },
        { name: 'startupDelay', label: gettext('Startup delay (seconds)'), min: 0, max: 86400 },
        { name: 'maxParallelStarts', label: gettext('Maximum parallel starts'), min: 1, max: 64 },
        { name: 'nvmeIoQueues', label: gettext('NVMe-oF I/O queues (0 = default)'), min: 0, max: 65535 },
        { name: 'guestDependencies', label: gettext('Guest dependencies (JSON)'), type: 'graph' },
    ];

    const html = (value) => Ext.String.htmlEncode(value == null ? '' : String(value));
    const own = (object, key) => Object.prototype.hasOwnProperty.call(object, key);
    const seconds = (value) => value == null ? '' : `${Math.floor(value)} s`;
    const date = (value) => value ? Ext.Date.format(new Date(value * 1000), 'Y-m-d H:i:s') : '';
    const yesNo = (value) => value == null ? '' : value ? gettext('Yes') : gettext('No');
    const list = (value) => html((value || []).join(', '));
    const guestStorages = (value, metadata, record) => {
        const storages = (value || []).slice();
        if (record.get('hostPathDependencies')) {
            storages.push(gettext('Host path'));
        }
        return list(storages);
    };
    const nodePath = (node) => `/nodes/${encodeURIComponent(node)}/storage-dependencies`;

    function failureText(response) {
        const result = response.result || {};
        const details = Object.values(result.errors || {}).join('\n');
        return details || result.message || response.statusText || gettext('Request failed');
    }

    function editorField(setting) {
        const field = {
            name: setting.name,
            itemId: setting.name,
            fieldLabel: setting.label,
            flex: 1,
        };
        if (setting.type === 'boolean') {
            field.xtype = 'checkboxfield';
        } else if (setting.type === 'graph') {
            field.xtype = 'textareafield';
            field.height = 115;
            field.emptyText = '{"104":[101]}';
            field.maxLength = 256 * 1024;
            field.validator = (text) => {
                try {
                    const graph = JSON.parse(text);
                    if (graph && typeof graph === 'object' && !Array.isArray(graph)) {
                        return true;
                    }
                } catch (error) {
                    return gettext('Enter a valid JSON object.');
                }
                return gettext('Enter a valid JSON object.');
            };
        } else {
            field.xtype = 'numberfield';
            field.allowDecimals = false;
            field.allowBlank = false;
            field.minValue = setting.min;
            field.maxValue = setting.max;
        }
        return field;
    }

    function fieldValue(setting, value) {
        return setting.type === 'graph' ? JSON.stringify(value, null, 2) : value;
    }

    function canEdit(config, setting) {
        return config.canModify && (setting.type !== 'graph' || config.canModifyDependencies);
    }

    Ext.define('PVE.storageDependencies.Settings', {
        extend: 'Ext.panel.Panel',
        xtype: 'pveStorageDependenciesSettings',
        layout: 'fit',

        initComponent: function () {
            const panel = this;
            panel.url = panel.nodename ? `${nodePath(panel.nodename)}/config` : '/cluster/storage-dependencies';
            panel.items = [{
                xtype: 'form',
                itemId: 'settingsForm',
                scrollable: true,
                bodyPadding: 12,
                fieldDefaults: { labelWidth: 230 },
                items: settings.map((setting) => {
                    const field = editorField(setting);
                    if (!panel.nodename) {
                        return field;
                    }
                    return {
                        xtype: 'fieldcontainer',
                        layout: { type: 'hbox', align: 'top' },
                        items: [field, {
                            xtype: 'checkboxfield',
                            itemId: `${setting.name}Override`,
                            boxLabel: gettext('Override'),
                            submitValue: false,
                            margin: '0 0 0 12',
                            listeners: {
                                change: (toggle, value) => {
                                    const config = panel.configData;
                                    if (!config || panel.applyingConfig) {
                                        return;
                                    }
                                    const input = panel.down(`#${setting.name}`);
                                    if (!value) {
                                        input.setValue(fieldValue(setting, config.global[setting.name]));
                                    }
                                    input.setDisabled(!value);
                                },
                            },
                        }],
                    };
                }),
            }];
            panel.tbar = [{
                text: gettext('Reload'),
                iconCls: 'fa fa-refresh',
                handler: () => panel.readConfig(),
            }, {
                text: gettext('Save'),
                itemId: 'save',
                disabled: true,
                handler: () => panel.saveConfig(),
            }, '->', { xtype: 'tbtext', itemId: 'message' }];
            panel.callParent();
            panel.on('afterrender', panel.readConfig, panel, { single: true });
        },

        readConfig: function () {
            const panel = this;
            panel.setLoading(true);
            panel.down('#save').setDisabled(true);
            Proxmox.Utils.API2Request({
                url: panel.url,
                method: 'GET',
                success: (response) => {
                    if (panel.destroyed) {
                        return;
                    }
                    panel.setLoading(false);
                    panel.down('#message').setText('');
                    panel.applyConfig(response.result.data);
                },
                failure: (response) => {
                    if (panel.destroyed) {
                        return;
                    }
                    panel.setLoading(false);
                    panel.down('#message').setText(html(failureText(response)));
                },
            });
        },

        applyConfig: function (config) {
            const panel = this;
            panel.configData = config;
            panel.applyingConfig = true;
            for (const setting of settings) {
                const input = panel.down(`#${setting.name}`);
                const overridden = own(config.overrides, setting.name);
                if (panel.nodename) {
                    const toggle = panel.down(`#${setting.name}Override`);
                    toggle.setDisabled(!canEdit(config, setting));
                    toggle.setValue(overridden);
                }
                input.setValue(fieldValue(setting, config.effective[setting.name]));
                input.setDisabled(!canEdit(config, setting) || (panel.nodename && !overridden));
            }
            panel.down('#save').setDisabled(!config.canModify);
            panel.applyingConfig = false;
        },

        saveConfig: function () {
            const panel = this;
            const config = panel.configData;
            if (!config?.canModify || !panel.down('#settingsForm').getForm().isValid()) {
                return;
            }
            const params = { digest: config.digest };
            const reset = [];
            for (const setting of settings) {
                if (!canEdit(config, setting)) {
                    continue;
                }
                const name = setting.name;
                const overridden = own(config.overrides, name);
                if (panel.nodename && !panel.down(`#${name}Override`).getValue()) {
                    if (overridden) {
                        reset.push(name);
                    }
                    continue;
                }
                let value = panel.down(`#${name}`).getValue();
                if (setting.type === 'graph') {
                    value = JSON.stringify(JSON.parse(value));
                } else if (setting.type === 'boolean') {
                    value = value ? 1 : 0;
                }
                const current = setting.type === 'graph' ? JSON.stringify(config.effective[name]) :
                    setting.type === 'boolean' ? Number(config.effective[name]) : config.effective[name];
                if (value !== current || (panel.nodename && !overridden)) {
                    params[name] = value;
                }
            }
            if (reset.length) {
                params.delete = reset.join(',');
            }
            if (Object.keys(params).length === 1) {
                return;
            }
            panel.setLoading(true);
            Proxmox.Utils.API2Request({
                url: panel.url,
                method: 'PUT',
                params,
                success: () => {
                    if (!panel.destroyed) {
                        panel.readConfig();
                    }
                },
                failure: (response) => {
                    if (!panel.destroyed) {
                        panel.setLoading(false);
                        const error = failureText(response);
                        Ext.Msg.alert(gettext('Error'), html(error).replace(/\n/g, '<br>'));
                    }
                },
            });
        },
    });

    function column(name, field, config = {}) {
        return { text: name, dataIndex: field, renderer: html, ...config };
    }

    function grid(itemId, gridTitle, columns, sorters = [], fields = []) {
        return {
            xtype: 'grid', itemId, title: gridTitle,
            store: { fields: [...columns.map((entry) => entry.dataIndex), ...fields], sorters },
            columns,
            viewConfig: { emptyText: gettext('No entries') },
        };
    }

    Ext.define('PVE.storageDependencies.Node', {
        extend: 'Ext.tab.Panel',
        xtype: 'pveStorageDependenciesNode',

        initComponent: function () {
            const panel = this;
            panel.items = [];
            if (panel.showStatus) {
                panel.items.push(
                    grid('guests', gettext('Guests'), [
                        column(gettext('Guest ID'), 'vmid', { width: 90 }),
                        column(gettext('Type'), 'type', { width: 72 }),
                        column(gettext('Name'), 'name', { minWidth: 100, flex: 1 }),
                        column(gettext('Status'), 'status', { width: 100 }),
                        column(gettext('Storages'), 'storages', { minWidth: 120, flex: 1, renderer: guestStorages }),
                        column(gettext('Prerequisites'), 'dependencies', { width: 110, renderer: list }),
                        column(gettext('Wait time'), 'waitingSeconds', { width: 96, renderer: seconds }),
                        column(gettext('Reason'), 'reason', { minWidth: 160, flex: 2 }),
                    ], [{ property: 'waitingSeconds', direction: 'DESC' }, 'vmid'], ['hostPathDependencies']),
                    grid('storages', gettext('Storages'), [
                        column(gettext('Storage'), 'id', { minWidth: 120, flex: 1 }),
                        column(gettext('Type'), 'type', { width: 110 }),
                        column(gettext('Available'), 'available', { width: 100, renderer: yesNo }),
                        column(gettext('Stable'), 'stable', { width: 90, renderer: yesNo }),
                        column(gettext('Stable for'), 'stableFor', { width: 100, renderer: seconds }),
                        column(gettext('Reason'), 'reason', { minWidth: 160, flex: 2 }),
                    ], ['id']),
                    grid('history', gettext('History'), [
                        column(gettext('Time'), 'timestamp', { width: 160, renderer: date }),
                        column(gettext('Guest ID'), 'vmid', { width: 90 }),
                        column(gettext('Type'), 'type', { width: 72 }),
                        column(gettext('Event'), 'event', { width: 110 }),
                        column(gettext('Reason'), 'reason', { minWidth: 170, flex: 1 }),
                        column(gettext('Task ID'), 'upid', { minWidth: 130, flex: 1 }),
                    ], [{ property: 'timestamp', direction: 'DESC' }]),
                );
                panel.dockedItems = [{
                    xtype: 'toolbar', dock: 'bottom',
                    items: [{ xtype: 'tbtext', itemId: 'statusMessage' }],
                }];
            }
            panel.items.push({
                xtype: 'pveStorageDependenciesSettings',
                title: gettext('Settings'),
                nodename: panel.nodename,
            });
            panel.callParent();
            if (panel.showStatus) {
                panel.on('afterrender', () => {
                    panel.refreshStatus();
                    panel.statusTask = Ext.TaskManager.start({ run: () => panel.refreshStatus(), interval: 10000 });
                }, panel, { single: true });
                panel.on('beforedestroy', () => {
                    if (panel.statusTask) {
                        Ext.TaskManager.stop(panel.statusTask);
                    }
                });
            }
        },

        refreshStatus: function () {
            const panel = this;
            if (panel.statusRequest || panel.destroyed) {
                return;
            }
            panel.statusRequest = true;
            const statusMessage = (message) => panel.down('#statusMessage').setText(html(message));
            Proxmox.Utils.API2Request({
                url: `${nodePath(panel.nodename)}/status`,
                method: 'GET',
                success: (response) => {
                    panel.statusRequest = false;
                    if (panel.destroyed) {
                        return;
                    }
                    const { snapshot, history } = response.result.data;
                    panel.down('#guests').getStore().loadData(snapshot?.guests || []);
                    panel.down('#storages').getStore().loadData(snapshot?.storages || []);
                    panel.down('#history').getStore().loadData(history);
                    if (!snapshot) {
                        statusMessage(gettext('Waiting for the first status update.'));
                        return;
                    }
                    const status = [
                        `${gettext('Last update')} ${date(snapshot.updatedAt)}`,
                        !snapshot.enabled ? gettext('Management disabled') :
                            snapshot.armed ? gettext('Autostart queue armed') : gettext('Autostart queue idle'),
                        snapshot.quorate === false ? gettext('No quorum') : '',
                        snapshot.error || '',
                    ];
                    statusMessage(status.filter(Boolean).join(' · '));
                },
                failure: (response) => {
                    panel.statusRequest = false;
                    if (!panel.destroyed) {
                        statusMessage(failureText(response));
                    }
                },
            });
        },
    });

    Ext.define('PVE.storageDependencies.Navigation', {
        override: 'PVE.panel.Config',

        initComponent: function () {
            const panel = this;
            const caps = Ext.state.Manager.get('GuiCap') || {};
            const itemId = 'storage-dependencies';
            if (!Array.isArray(panel.items) || panel.items.some((item) => item.itemId === itemId)) {
                panel.callParent();
                return;
            }
            if (Ext.getClassName(panel) === 'PVE.dc.Config' && (caps.dc?.['Sys.Audit'] || caps.dc?.['Sys.Modify'])) {
                panel.items.push({
                    xtype: 'pveStorageDependenciesSettings',
                    title,
                    itemId,
                    iconCls: 'fa fa-database',
                });
            }
            if (Ext.getClassName(panel) === 'PVE.node.Config' && (caps.nodes?.['Sys.Audit'] || caps.nodes?.['Sys.Modify'])) {
                panel.items.push({
                    xtype: 'pveStorageDependenciesNode',
                    title,
                    itemId,
                    iconCls: 'fa fa-database',
                    nodename: panel.pveSelNode.data.node,
                    showStatus: !!caps.nodes['Sys.Audit'],
                });
            }
            panel.callParent();
        },
    });
}());
