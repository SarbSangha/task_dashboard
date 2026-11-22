import { useState, useEffect } from 'react';
import '../../SettingSidebar.css';
import { useAuth } from '../../../../context/AuthContext';
import { AvatarUpload } from '../../../profile/AvatarUpload';
import { authAPI } from '../../../../services/api';
import { useCustomDialogs } from '../../../common/CustomDialogs';
import SettingsPanelShell from '../SettingsPanelShell';
import './ProfilePanel.css';

const ProfileSettingsPanel = ({ isOpen, onClose }) => {
  const { showAlert } = useCustomDialogs();
  const { user, updateUser, clearAvatarCache } = useAuth();
  
  const [profileData, setProfileData] = useState({
    name: '',
    email: '',
    position: '',
    department: '',
    employeeId: '',
    flag: '',
    avatar: null
  });

  const [requestChangeFlag, setRequestChangeFlag] = useState('');
  const [statusMessage, setStatusMessage] = useState('');
  const [departmentOptions, setDepartmentOptions] = useState([]);
  const [employeeIdOptions, setEmployeeIdOptions] = useState([]);

  const POSITION_OPTIONS = ['NORMAL', 'FACULTY', 'HOD', 'SPOC', 'ADMIN'];

  // Stored positions can be lowercase ("admin") while the dropdown offers
  // uppercase options - without this the select silently showed NORMAL and
  // submitting would have changed the user's position.
  const normalizePosition = (value) => {
    const match = POSITION_OPTIONS.find((opt) => opt.toLowerCase() === `${value || ''}`.trim().toLowerCase());
    return match || value || '';
  };

  const buildProfileData = () => ({
    name: user?.name || '',
    email: user?.email || '',
    position: normalizePosition(user?.position),
    department: user?.department || '',
    employeeId: user?.employeeId || '',
    flag: user?.department || '',
    avatar: user?.avatar || null
  });

  useEffect(() => {
    if (!isOpen || !user?.id) return;
    setProfileData(buildProfileData());
  }, [isOpen, user?.id]);

  useEffect(() => {
    if (!isOpen) return;
    setProfileData((prev) => ({ ...prev, avatar: user?.avatar || null }));
  }, [isOpen, user?.avatar]);

  useEffect(() => {
    if (!isOpen) return;
    const loadOptions = async () => {
      try {
        const [departmentsRes, employeeIdsRes] = await Promise.all([
          authAPI.getDepartments(),
          authAPI.getEmployeeIdOptions()
        ]);
        setDepartmentOptions(departmentsRes.departments || []);
        setEmployeeIdOptions(employeeIdsRes.options || []);
        setProfileData(prev => (
          !prev.employeeId && employeeIdsRes.suggested
            ? { ...prev, employeeId: employeeIdsRes.suggested }
            : prev
        ));
      } catch (error) {
        setStatusMessage(error?.response?.data?.detail || 'Failed to load dropdown options');
      }
    };
    loadOptions();
  }, [isOpen]);

  useEffect(() => {
    if (!isOpen) return;
    const loadLatestStatus = async () => {
      try {
        const response = await authAPI.getLatestProfileChange();
        const request = response?.request;
        if (request?.status === 'rejected' && request?.reviewNotes) {
          setStatusMessage(`Your previous profile request was denied: ${request.reviewNotes}`);
        }
      } catch {
        // silent
      }
    };
    loadLatestStatus();
  }, [isOpen]);

  const handleAvatarUpdate = (newAvatar) => {
    setProfileData(prev => ({ ...prev, avatar: newAvatar }));
    clearAvatarCache(user?.id);
    updateUser({ avatar: newAvatar });
  };

  const handleSubmitFlagRequest = async () => {
    if (requestChangeFlag.trim()) {
      await showAlert(`Flag change request submitted: ${requestChangeFlag}`, { title: 'Request Submitted' });
      setRequestChangeFlag('');
    }
  };

  const handleSaveProfile = async () => {
    try {
      const response = await authAPI.requestProfileChange({
        name: profileData.name,
        email: profileData.email,
        employee_id: profileData.employeeId,
        position: profileData.position,
        department: profileData.department
      });
      setStatusMessage(response.message || 'Request submitted');
    } catch (error) {
      const detail = error?.response?.data?.detail;
      if (Array.isArray(detail)) {
        setStatusMessage(detail.map((d) => `${d.loc?.[d.loc.length - 1]}: ${d.msg}`).join(', '));
      } else {
        setStatusMessage(detail || error.message || 'Failed to submit request');
      }
    }
  };


  // What the form started from - Submit only lights up once something
  // actually differs, and Reset puts it back.
  const original = buildProfileData();
  const isDirty = ['name', 'email', 'position', 'department', 'employeeId']
    .some((key) => `${profileData[key] || ''}` !== `${original[key] || ''}`);
  const statusTone = /denied|fail|error|invalid|required|not /i.test(statusMessage) ? 'error' : 'success';
  const setField = (key) => (event) => setProfileData({ ...profileData, [key]: event.target.value });

  if (!isOpen) return null;

  return (
    <SettingsPanelShell
      title="Profile"
      subtitle="Your name, photo and work details"
      icon="profile"
      onClose={onClose}
      footer={(
        <>
          <span className="sps-footer-note">Changes are sent to an admin for approval.</span>
          <button type="button" className="sps-btn" onClick={() => setProfileData(buildProfileData())} disabled={!isDirty}>
            Reset
          </button>
          <button type="button" className="sps-btn is-primary" onClick={handleSaveProfile} disabled={!isDirty}>
            Submit changes
          </button>
        </>
      )}
    >
      {statusMessage && (
        <div className={`sps-alert tone-${statusTone}`} role="status">{statusMessage}</div>
      )}

      <section className="sps-card prf-hero">
        <AvatarUpload
          currentAvatar={profileData.avatar}
          onAvatarUpdate={handleAvatarUpdate}
          name={profileData.name || user?.name}
        />
        <div className="prf-hero-text">
          <span className="prf-hero-name">{profileData.name || user?.name || 'Your name'}</span>
          <span className="prf-hero-email">{profileData.email || user?.email}</span>
          <span className="prf-hero-chips">
            {profileData.position && <span className="sps-chip is-primary">{profileData.position}</span>}
            {profileData.department
              && `${profileData.department}`.toLowerCase() !== `${profileData.position}`.toLowerCase()
              && <span className="sps-chip">{profileData.department}</span>}
          </span>
        </div>
      </section>

      <section className="sps-section">
        <h4 className="sps-section-title">Personal details</h4>
        <div className="sps-grid">
          <div className="sps-field is-full">
            <label htmlFor="prf-name">Full name</label>
            <input id="prf-name" type="text" value={profileData.name} onChange={setField('name')} placeholder="Enter your full name" />
          </div>
          <div className="sps-field is-full">
            <label htmlFor="prf-email">Email</label>
            <input id="prf-email" type="email" value={profileData.email} onChange={setField('email')} placeholder="your@email.com" />
          </div>
        </div>
      </section>

      <section className="sps-section">
        <h4 className="sps-section-title">Work details</h4>
        <div className="sps-grid">
          <div className="sps-field">
            <label htmlFor="prf-position">Position</label>
            <select id="prf-position" value={profileData.position} onChange={setField('position')}>
              {POSITION_OPTIONS.map((opt) => (
                <option key={opt} value={opt}>{opt}</option>
              ))}
            </select>
          </div>
          <div className="sps-field">
            <label htmlFor="prf-employee-id">Employee ID</label>
            <input
              id="prf-employee-id"
              type="text"
              value={profileData.employeeId}
              onChange={setField('employeeId')}
              list="employee-id-options"
              placeholder="EMP-2026-0001"
            />
            <datalist id="employee-id-options">
              {employeeIdOptions.map((id) => (
                <option key={id} value={id} />
              ))}
            </datalist>
          </div>
          <div className="sps-field is-full">
            <label htmlFor="prf-department">Department</label>
            <select id="prf-department" value={profileData.department} onChange={setField('department')}>
              {departmentOptions.length === 0 && (
                <option value={profileData.department || ''}>{profileData.department || 'Select Department'}</option>
              )}
              {departmentOptions.map((dep) => (
                <option key={dep} value={dep}>{dep}</option>
              ))}
            </select>
          </div>
        </div>
      </section>

      <section className="sps-section">
        <h4 className="sps-section-title">Position flag</h4>
        <div className="sps-card">
          <div className="sps-row">
            <span className="sps-row-icon" aria-hidden="true">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d="M14.4 6L14 4H5v17h2v-7h5.6l.4 2h7V6z" /></svg>
            </span>
            <span className="sps-row-text">
              <span className="sps-row-hint">Current flag</span>
              <span className="sps-row-title">{profileData.flag || 'Not set'}</span>
            </span>
          </div>
          <div className="prf-flag-request">
            <select
              className="sps-select"
              value={requestChangeFlag}
              onChange={(e) => setRequestChangeFlag(e.target.value)}
              aria-label="Request a new flag"
            >
              <option value="">Request a different flag…</option>
              <option value="HOD">HOD</option>
              <option value="FACULTY">FACULTY</option>
              <option value="NORMAL">NORMAL</option>
            </select>
            <button
              type="button"
              className="sps-btn"
              onClick={handleSubmitFlagRequest}
              disabled={!requestChangeFlag}
            >
              Request
            </button>
          </div>
        </div>
      </section>
    </SettingsPanelShell>
  );
};

export default ProfileSettingsPanel;
