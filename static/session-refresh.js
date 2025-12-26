/**
 * 全局 Session 刷新工具
 * 在页面加载时自动刷新 session，确保用户权限最新
 */

// 刷新 session
async function refreshSession() {
  try {
    const response = await fetch('/api/auth/refresh', { 
      method: 'POST',
      credentials: 'include'
    });
    
    if (response.ok) {
      const data = await response.json();
      if (data.success) {
        console.log('[Session已刷新]', data.user?.username || '');
        return data.user;
      } else if (response.status === 401) {
        // 未登录，跳过
        console.debug('[Session刷新跳过] 用户未登录');
        return null;
      }
    }
    return null;
  } catch (error) {
    console.debug('[Session刷新失败]', error.message);
    return null;
  }
}

// 在页面加载时自动刷新 session（排除登录页面）
if (typeof window !== 'undefined' && !window.location.pathname.includes('/login')) {
  // 页面加载完成后自动刷新
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
      refreshSession();
    });
  } else {
    // 如果DOM已经加载完成，立即刷新
    refreshSession();
  }
}

// 导出供其他脚本使用
if (typeof window !== 'undefined') {
  window.refreshSession = refreshSession;
}
