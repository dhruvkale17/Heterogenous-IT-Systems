import { NavLink, Outlet } from "react-router-dom";
import { useAuth } from "../AuthContext";
import { testids } from "../testids";

export default function Layout() {
  const { user, logout } = useAuth();

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">Leave Management System</div>
        <nav>
          <NavLink data-testid={testids.navDashboard} to="/dashboard">
            Dashboard
          </NavLink>
          <NavLink data-testid={testids.navApply} to="/apply">
            Apply Leave
          </NavLink>
          <NavLink data-testid={testids.navMyLeaves} to="/my-leaves">
            My Leaves
          </NavLink>
          {user?.role === "manager" && (
            <NavLink data-testid={testids.navApprovals} to="/approvals">
              Approvals
            </NavLink>
          )}
        </nav>
        <div className="user-box">
          <span data-testid={testids.navUserName}>{user?.full_name}</span>
          <button data-testid={testids.navLogout} onClick={() => logout()}>
            Log out
          </button>
        </div>
      </header>
      <main className="content">
        <Outlet />
      </main>
    </div>
  );
}
