import React, { useEffect, useState, useCallback } from 'react';
import {
  fetchAllUsers,
  createAdminUser,
  updateAdminUserRole,
  updateAdminUserStatus,
  resetAdminUserPassword,
  unlockAdminUser,
  fetchUserAuditLogs,
} from '../../services/adminService';

const ROLE_STYLES = {
  super_admin: 'bg-purple-100 text-purple-800 border-purple-300',
  admin: 'bg-emerald-100 text-emerald-800 border-emerald-300',
  collector: 'bg-blue-100 text-blue-800 border-blue-300',
  driver: 'bg-amber-100 text-amber-800 border-amber-300',
  citizen: 'bg-slate-100 text-slate-700 border-slate-300',
};

const ALL_ROLES = ['super_admin', 'admin', 'collector', 'driver', 'citizen'];

const UserManagementTab = ({ currentUser }) => {
  const actorRole = (currentUser?.role || '').toLowerCase();
  const isSuperAdmin = actorRole === 'super_admin';

  const [users, setUsers] = useState([]);
  const [auditLogs, setAuditLogs] = useState([]);
  const [loading, setLoading] = useState(false);
  const [search, setSearch] = useState('');
  const [roleFilter, setRoleFilter] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [feedback, setFeedback] = useState(null);
  const [showCreate, setShowCreate] = useState(false);
  const [showAudit, setShowAudit] = useState(false);
  const [resetTarget, setResetTarget] = useState(null);
  const [newPassword, setNewPassword] = useState('');
  const [form, setForm] = useState({
    full_name: '',
    email: '',
    password: '',
    role: 'driver',
    ward: '',
    phone: '',
    employee_id: '',
  });

  const allowedCreateRoles = isSuperAdmin ? ALL_ROLES : ['collector', 'driver', 'citizen'];

  const loadUsers = useCallback(async () => {
    setLoading(true);
    try {
      const params = {};
      if (search.trim()) params.search = search.trim();
      if (roleFilter) params.role = roleFilter;
      if (statusFilter === 'active') params.is_active = true;
      if (statusFilter === 'inactive') params.is_active = false;
      const data = await fetchAllUsers(params);
      setUsers(Array.isArray(data) ? data : []);
    } finally {
      setLoading(false);
    }
  }, [search, roleFilter, statusFilter]);

  const loadAudit = useCallback(async () => {
    if (!isSuperAdmin) return;
    const data = await fetchUserAuditLogs(100);
    setAuditLogs(Array.isArray(data) ? data : []);
  }, [isSuperAdmin]);

  useEffect(() => {
    loadUsers();
  }, [loadUsers]);

  useEffect(() => {
    if (showAudit && isSuperAdmin) loadAudit();
  }, [showAudit, isSuperAdmin, loadAudit]);

  const notify = (type, text) => {
    setFeedback({ type, text });
    setTimeout(() => setFeedback(null), 5000);
  };

  const canManageTarget = (target) => {
    if (isSuperAdmin) return true;
    return !['admin', 'super_admin'].includes((target.role || '').toLowerCase());
  };

  const handleCreate = async (e) => {
    e.preventDefault();
    try {
      await createAdminUser(form);
      setShowCreate(false);
      setForm({ full_name: '', email: '', password: '', role: 'driver', ward: '', phone: '', employee_id: '' });
      notify('success', 'User account created.');
      loadUsers();
      if (showAudit && isSuperAdmin) loadAudit();
    } catch (err) {
      notify('error', err?.response?.data?.detail || 'Failed to create user.');
    }
  };

  const handleRoleChange = async (target, nextRole) => {
    try {
      await updateAdminUserRole(target.id, nextRole);
      notify('success', `Role updated to ${nextRole}.`);
      loadUsers();
      if (showAudit && isSuperAdmin) loadAudit();
    } catch (err) {
      notify('error', err?.response?.data?.detail || 'Failed to update role.');
    }
  };

  const handleToggleStatus = async (target) => {
    try {
      await updateAdminUserStatus(target.id, !target.is_active);
      notify('success', target.is_active ? 'Account deactivated.' : 'Account activated.');
      loadUsers();
      if (showAudit && isSuperAdmin) loadAudit();
    } catch (err) {
      notify('error', err?.response?.data?.detail || 'Failed to update status.');
    }
  };

  const handleUnlock = async (target) => {
    try {
      await unlockAdminUser(target.id);
      notify('success', 'Account unlocked.');
      loadUsers();
      if (showAudit && isSuperAdmin) loadAudit();
    } catch (err) {
      notify('error', err?.response?.data?.detail || 'Failed to unlock account.');
    }
  };

  const handleResetPassword = async (e) => {
    e.preventDefault();
    if (!resetTarget) return;
    try {
      await resetAdminUserPassword(resetTarget.id, newPassword);
      setResetTarget(null);
      setNewPassword('');
      notify('success', 'Password reset successfully.');
      loadUsers();
      if (showAudit && isSuperAdmin) loadAudit();
    } catch (err) {
      notify('error', err?.response?.data?.detail || 'Failed to reset password.');
    }
  };

  return (
    <div className="space-y-6">
      {feedback && (
        <div
          className={`px-4 py-2.5 rounded-lg text-xs font-semibold border ${
            feedback.type === 'success'
              ? 'bg-emerald-50 text-emerald-800 border-emerald-200'
              : 'bg-red-50 text-red-700 border-red-200'
          }`}
        >
          {feedback.text}
        </div>
      )}

      <div className="bg-white border border-border-subtle rounded-xl shadow-ambient overflow-hidden">
        <div className="p-4 border-b border-border-subtle bg-slate-50 flex flex-col lg:flex-row justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search name, email, phone, ID..."
              className="px-3 py-1.5 text-xs bg-white border border-slate-200 rounded-lg focus:outline-none focus:border-[#005c2b] w-56"
            />
            <select
              value={roleFilter}
              onChange={(e) => setRoleFilter(e.target.value)}
              className="px-2.5 py-1.5 text-xs bg-white border border-slate-200 rounded-lg"
            >
              <option value="">All Roles</option>
              {ALL_ROLES.map((r) => (
                <option key={r} value={r}>{r}</option>
              ))}
            </select>
            <select
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
              className="px-2.5 py-1.5 text-xs bg-white border border-slate-200 rounded-lg"
            >
              <option value="">All Status</option>
              <option value="active">Active</option>
              <option value="inactive">Inactive</option>
            </select>
          </div>
          <div className="flex items-center gap-2">
            {isSuperAdmin && (
              <button
                onClick={() => setShowAudit((v) => !v)}
                className="px-3 py-1.5 text-xs font-bold rounded-lg border border-slate-300 bg-white hover:bg-slate-100 cursor-pointer"
              >
                {showAudit ? 'Hide Audit Log' : 'Audit Log'}
              </button>
            )}
            <button
              onClick={() => setShowCreate(true)}
              className="px-3 py-1.5 text-xs font-bold rounded-lg bg-[#005c2b] text-white hover:bg-[#004a22] cursor-pointer"
            >
              + Create User
            </button>
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs font-semibold text-slate-600">
            <thead>
              <tr className="border-b border-border-subtle bg-slate-50 text-slate-400 font-bold uppercase text-[10px] tracking-wider">
                <th className="py-3 px-4">User</th>
                <th className="py-3 px-4">Employee ID</th>
                <th className="py-3 px-4">Role</th>
                <th className="py-3 px-4">Ward</th>
                <th className="py-3 px-4">Status</th>
                <th className="py-3 px-4 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border-subtle">
              {loading ? (
                <tr><td colSpan={6} className="py-8 text-center text-slate-400">Loading users...</td></tr>
              ) : users.length === 0 ? (
                <tr><td colSpan={6} className="py-8 text-center text-slate-400">No users found.</td></tr>
              ) : (
                users.map((u) => {
                  const roleKey = (u.role || '').toLowerCase();
                  const manageable = canManageTarget(u);
                  return (
                    <tr key={u.id} className="hover:bg-slate-50/50">
                      <td className="py-3 px-4">
                        <div className="text-slate-900 font-bold">{u.full_name}</div>
                        <div className="text-[11px] font-normal text-slate-500">{u.email || u.phone || '—'}</div>
                      </td>
                      <td className="py-3 px-4 text-slate-500">{u.employee_id || '—'}</td>
                      <td className="py-3 px-4">
                        {isSuperAdmin ? (
                          <select
                            value={roleKey}
                            onChange={(e) => handleRoleChange(u, e.target.value)}
                            className={`px-2 py-0.5 rounded-full text-[10px] font-bold border ${ROLE_STYLES[roleKey] || ROLE_STYLES.citizen}`}
                          >
                            {ALL_ROLES.map((r) => (
                              <option key={r} value={r}>{r}</option>
                            ))}
                          </select>
                        ) : (
                          <span className={`px-2 py-0.5 rounded-full text-[10px] font-bold border ${ROLE_STYLES[roleKey] || ROLE_STYLES.citizen}`}>
                            {roleKey}
                          </span>
                        )}
                      </td>
                      <td className="py-3 px-4 text-slate-500">{u.ward || '—'}</td>
                      <td className="py-3 px-4">
                        <span className={`px-2 py-0.5 rounded-full text-[10px] font-bold border ${
                          u.is_locked
                            ? 'bg-amber-50 text-amber-800 border-amber-300'
                            : u.is_active
                            ? 'bg-emerald-50 text-emerald-800 border-emerald-200'
                            : 'bg-red-50 text-red-700 border-red-200'
                        }`}>
                          {u.is_locked ? 'Locked' : u.is_active ? 'Active' : 'Inactive'}
                        </span>
                      </td>
                      <td className="py-3 px-4 text-right space-x-2 whitespace-nowrap">
                        {manageable && (
                          <button
                            onClick={() => handleToggleStatus(u)}
                            className="px-2 py-1 text-[10px] rounded border border-slate-300 hover:bg-slate-100 cursor-pointer"
                          >
                            {u.is_active ? 'Deactivate' : 'Activate'}
                          </button>
                        )}
                        {manageable && u.is_locked && (
                          <button
                            onClick={() => handleUnlock(u)}
                            className="px-2 py-1 text-[10px] rounded border border-amber-300 bg-amber-50 text-amber-800 cursor-pointer"
                          >
                            Unlock
                          </button>
                        )}
                        {isSuperAdmin && (
                          <button
                            onClick={() => { setResetTarget(u); setNewPassword(''); }}
                            className="px-2 py-1 text-[10px] rounded border border-purple-300 bg-purple-50 text-purple-800 cursor-pointer"
                          >
                            Reset Password
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>

      {isSuperAdmin && showAudit && (
        <div className="bg-white border border-border-subtle rounded-xl shadow-ambient overflow-hidden">
          <div className="p-4 border-b border-border-subtle bg-slate-50 font-bold text-sm">
            User Management Audit History
          </div>
          <div className="overflow-x-auto max-h-80">
            <table className="w-full text-left text-xs text-slate-600">
              <thead>
                <tr className="border-b border-border-subtle bg-slate-50 text-slate-400 font-bold uppercase text-[10px]">
                  <th className="py-2 px-4">Time</th>
                  <th className="py-2 px-4">Actor</th>
                  <th className="py-2 px-4">Action</th>
                  <th className="py-2 px-4">Target</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border-subtle">
                {auditLogs.map((log) => (
                  <tr key={log.id}>
                    <td className="py-2 px-4 whitespace-nowrap">{log.created_at ? new Date(log.created_at).toLocaleString() : '—'}</td>
                    <td className="py-2 px-4">{log.actor_email || log.actor_role || '—'}</td>
                    <td className="py-2 px-4 font-bold">{log.action}</td>
                    <td className="py-2 px-4">{log.target_email || log.target_user_id || '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {showCreate && (
        <div className="fixed inset-0 z-50 bg-black/40 flex items-center justify-center p-4">
          <form onSubmit={handleCreate} className="bg-white rounded-xl shadow-xl p-6 w-full max-w-md space-y-3">
            <h3 className="font-bold text-base text-slate-900">Create User Account</h3>
            <input required placeholder="Full name" value={form.full_name} onChange={(e) => setForm({ ...form, full_name: e.target.value })} className="w-full px-3 py-2 text-xs border rounded-lg" />
            <input required type="email" placeholder="Email" value={form.email} onChange={(e) => setForm({ ...form, email: e.target.value })} className="w-full px-3 py-2 text-xs border rounded-lg" />
            <input required type="password" minLength={8} placeholder="Password (min 8 chars)" value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} className="w-full px-3 py-2 text-xs border rounded-lg" />
            <select value={form.role} onChange={(e) => setForm({ ...form, role: e.target.value })} className="w-full px-3 py-2 text-xs border rounded-lg">
              {allowedCreateRoles.map((r) => <option key={r} value={r}>{r}</option>)}
            </select>
            <div className="grid grid-cols-2 gap-2">
              <input placeholder="Ward (optional)" value={form.ward} onChange={(e) => setForm({ ...form, ward: e.target.value })} className="px-3 py-2 text-xs border rounded-lg" />
              <input placeholder="Employee ID (optional)" value={form.employee_id} onChange={(e) => setForm({ ...form, employee_id: e.target.value })} className="px-3 py-2 text-xs border rounded-lg" />
            </div>
            <input placeholder="Phone (optional)" value={form.phone} onChange={(e) => setForm({ ...form, phone: e.target.value })} className="w-full px-3 py-2 text-xs border rounded-lg" />
            <div className="flex justify-end gap-2 pt-2">
              <button type="button" onClick={() => setShowCreate(false)} className="px-3 py-1.5 text-xs border rounded-lg cursor-pointer">Cancel</button>
              <button type="submit" className="px-4 py-1.5 text-xs font-bold bg-[#005c2b] text-white rounded-lg cursor-pointer">Create</button>
            </div>
          </form>
        </div>
      )}

      {resetTarget && (
        <div className="fixed inset-0 z-50 bg-black/40 flex items-center justify-center p-4">
          <form onSubmit={handleResetPassword} className="bg-white rounded-xl shadow-xl p-6 w-full max-w-sm space-y-3">
            <h3 className="font-bold text-base text-slate-900">Reset Password</h3>
            <p className="text-xs text-slate-500">Account: {resetTarget.email || resetTarget.full_name}</p>
            <input required type="password" minLength={8} placeholder="New password (min 8 chars)" value={newPassword} onChange={(e) => setNewPassword(e.target.value)} className="w-full px-3 py-2 text-xs border rounded-lg" />
            <div className="flex justify-end gap-2 pt-2">
              <button type="button" onClick={() => setResetTarget(null)} className="px-3 py-1.5 text-xs border rounded-lg cursor-pointer">Cancel</button>
              <button type="submit" className="px-4 py-1.5 text-xs font-bold bg-purple-700 text-white rounded-lg cursor-pointer">Reset</button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
};

export default UserManagementTab;
