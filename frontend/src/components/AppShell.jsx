import { NavLink, useNavigate } from "react-router-dom";
import { useDispatch, useSelector } from "react-redux";

import { logoutStudy } from "../logoutStudy";

export default function AppShell({ breadcrumb, children }) {
  const dispatch = useDispatch();
  const navigate = useNavigate();
  const participant = useSelector((state) => state.study.participant);
  const user = useSelector((state) => state.auth.user);
  const label = participant?.participant_id || user?.name || "Study";
  const initials = label
    .split(/\s+/)
    .map((part) => part[0])
    .join("")
    .slice(0, 2)
    .toUpperCase();

  function handleLogout() {
    dispatch(logoutStudy()).then(() => {
      navigate("/login", { replace: true });
    });
  }

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="sidebar-brand">VEA</div>
        <nav className="sidebar-nav">
          <NavLink to="/questions" className="sidebar-link active">
            Mark
          </NavLink>
        </nav>
      </aside>
      <div className="main-area">
        <header className="topbar">
          <div className="breadcrumb">{breadcrumb}</div>
          <div className="topbar-actions">
            <span className="status-dot" />
            <span className="status-text">Prototype</span>
            {participant ? (
              <button type="button" className="button-secondary logout-button" onClick={handleLogout}>
                Log out
              </button>
            ) : null}
            <div className="avatar">{initials}</div>
          </div>
        </header>
        <main className="page-content">{children}</main>
      </div>
    </div>
  );
}
