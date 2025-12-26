import os
import importlib.util
import sys as pysys
from flask import Flask, render_template, redirect, session


def create_app():
    base_dir = os.path.dirname(__file__)
    app = Flask(__name__, template_folder=os.path.join(base_dir, 'templates'))
    app.secret_key = 'sys-mdocs-secret'
    app.config['TEMPLATES_AUTO_RELOAD'] = True
    
    # 添加CORS支持，允许远程IP访问
    @app.after_request
    def after_request(response):
        response.headers.add('Access-Control-Allow-Origin', '*')
        response.headers.add('Access-Control-Allow-Headers', 'Content-Type,Authorization')
        response.headers.add('Access-Control-Allow-Methods', 'GET,PUT,POST,DELETE,OPTIONS')
        response.headers.add('Access-Control-Allow-Credentials', 'true')
        return response

    def load_module(name: str, file_path: str):
        spec = importlib.util.spec_from_file_location(name, file_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)  # type: ignore
        return module

    # Alias modules so dynamic imports inside blueprints resolve correctly
    try:
        config_mod = load_module('sys_config', os.path.join(base_dir, 'config.py'))
        pysys.modules['sys.config'] = config_mod
    except Exception:
        pass
    try:
        db_mod_alias = load_module('sys_db_alias', os.path.join(base_dir, 'db.py'))
        pysys.modules['sys.db'] = db_mod_alias
    except Exception:
        pass
    try:
        sec_mod = load_module('sys_security', os.path.join(base_dir, 'security.py'))
        pysys.modules['sys.security'] = sec_mod 
    except Exception:
        pass

    # 创建 sys.services 虚拟包
    if 'sys.services' not in pysys.modules:
        pysys.modules['sys.services'] = type(pysys)('sys.services')

    for key, rel in [
        ('sys.services.ai_service', 'services/ai_service.py'),
        ('sys.services.fs_service', 'services/fs_service.py'),
        ('sys.services.checklist_service', 'services/checklist_service.py'),
        ('sys.services.archive_service', 'services/archive_service.py'),
        ('sys.services.audit_service', 'services/audit_service.py'),
        ('sys.services.permission_service', 'services/permission_service.py'),
        ('sys.services.permission_db', 'services/permission_db.py'),
    ]:
        try:
            mod = load_module(key.replace('.', '_'), os.path.join(base_dir, rel))
            pysys.modules[key] = mod
            # 同时设置为 sys.services 包的属性
            setattr(pysys.modules['sys.services'], key.split('.')[-1], mod)
        except Exception as e:
            print(f"[WARNING] Failed to load {key}: {e}")

    # Page routes
    @app.route('/login')
    def login_page():
        return render_template('login.html')

    # 文件列表页
    @app.route('/files')
    def files_page():
        u = session.get('user')
        if not u:
            return redirect('/login')
        return render_template('files.html')

    @app.route('/my')
    def my_page():
        # 将“我的上传”统一到“文件”界面
        return redirect('/files')

    @app.route('/roles')
    def roles_page():
        u = session.get('user')
        if not u:
            return redirect('/login')
        if u.get('role') not in ('admin', 'mine_admin'):
            return redirect('/home')
        return render_template('roles.html', user=u)
    
    @app.route('/permissions')
    def permissions_page():
        u = session.get('user')
        if not u:
            return redirect('/login')
        if u.get('role') != 'admin':
            return redirect('/home')
        return render_template('permissions.html', user=u)

    # 回收站独立页面
    @app.route('/trash')
    def trash_page():
        u = session.get('user')
        if not u:
            return redirect('/login')
        # 允许所有有删除权限的用户访问回收站（admin, mine_admin, check_admin, uploader）
        return render_template('trash.html', user=u)
    
    # 审批上传页面
    @app.route('/approvals')
    def approvals_page():
        u = session.get('user')
        if not u:
            return redirect('/login')
        return render_template('approvals.html', user=u)
    
    # 个人中心页面
    @app.route('/profile')
    def profile_page():
        u = session.get('user')
        if not u:
            return redirect('/login')
        return render_template('profile.html', user=u)

    # 电子信息柜页面
    @app.route('/cabinet')
    def cabinet_page():
        u = session.get('user')
        if not u:
            return redirect('/login')
        return render_template('cabinet.html', user=u)

    # AI文档问答页面
    @app.route('/ai_qa')
    def ai_qa_page():
        u = session.get('user')
        if not u:
            return redirect('/login')
        # admin角色不可访问
        if u.get('role') == 'admin':
            return redirect('/home')
        return render_template('ai_qa.html', user=u)

    @app.route('/versions')
    def versions_page():
        return render_template('versions.html')

    @app.route('/audit')
    def audit_page():
        return render_template('audit.html')

    @app.route('/settings')
    def settings_page():
        return render_template('settings.html')

    @app.route('/mines')
    def mines_page():
        u = session.get('user')
        if not u:
            return redirect('/login')
        # 页面已废弃：统一使用 /files 中的“管理矿区”弹窗
        return redirect('/files')

    @app.route('/home')
    def home_page():
        return render_template('home.html')

    @app.route('/')
    def root():
        return redirect('/home')

    # Silence Vite dev client requests (not used in CDN setup)
    @app.route('/@vite/client')
    def vite_client_stub():
        return ('', 204)

    # 先注册auth模块别名，因为其他blueprint需要导入它
    try:
        auth_mod = load_module('sys_auth', os.path.join(base_dir, 'blueprints', 'auth.py'))
        pysys.modules['sys.blueprints.auth'] = auth_mod
        pysys.modules['sys.blueprints'] = type(pysys)('sys.blueprints')  # 创建虚拟包
        pysys.modules['sys.blueprints'].auth = auth_mod
    except Exception as e:
        print(f"[ERROR] ❌ Failed to load auth module for aliasing: {e}")
        import traceback
        traceback.print_exc()

    # Register API blueprints individually so one failure doesn't block others
    try:
        # auth_mod 已经在上面加载了
        app.register_blueprint(auth_mod.bp_auth)
        print("[INFO] ✅ auth blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register auth blueprint: {e}")
        import traceback
        traceback.print_exc()
    try:
        upload_mod = load_module('sys_upload', os.path.join(base_dir, 'blueprints', 'upload.py'))
        app.register_blueprint(upload_mod.bp_upload)
        print("[INFO] ✅ upload blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register upload blueprint: {e}")
        import traceback
        traceback.print_exc()
    try:
        search_mod = load_module('sys_search', os.path.join(base_dir, 'blueprints', 'search.py'))
        app.register_blueprint(search_mod.bp_search)
        print("[INFO] ✅ search blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register search blueprint: {e}")
    try:
        stats_mod = load_module('sys_stats', os.path.join(base_dir, 'blueprints', 'stats.py'))
        app.register_blueprint(stats_mod.bp_stats)
        print("[INFO] ✅ stats blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register stats blueprint: {e}")
    try:
        files_mod = load_module('sys_files', os.path.join(base_dir, 'blueprints', 'files.py'))
        app.register_blueprint(files_mod.bp_files)
        print("[INFO] ✅ files blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register files blueprint: {e}")
    try:
        users_mod = load_module('sys_users', os.path.join(base_dir, 'blueprints', 'users.py'))
        app.register_blueprint(users_mod.bp_users)
        print("[INFO] ✅ users blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register users blueprint: {e}")
    try:
        permissions_mod = load_module('sys_permissions', os.path.join(base_dir, 'blueprints', 'permissions.py'))
        app.register_blueprint(permissions_mod.bp_permissions)
        print("[INFO] ✅ permissions blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register permissions blueprint: {e}")
    try:
        mines_mod = load_module('sys_mines', os.path.join(base_dir, 'blueprints', 'mines.py'))
        app.register_blueprint(mines_mod.bp_mines)
        print("[INFO] ✅ mines blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register mines blueprint: {e}")
    try:
        approvals_mod = load_module('sys_approvals', os.path.join(base_dir, 'blueprints', 'approvals.py'))
        app.register_blueprint(approvals_mod.bp_approvals)
        print("[INFO] ✅ approvals blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register approvals blueprint: {e}")
    try:
        trash_mod = load_module('sys_trash', os.path.join(base_dir, 'blueprints', 'trash.py'))
        app.register_blueprint(trash_mod.bp_trash)
        print("[INFO] ✅ trash blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register trash blueprint: {e}")
    try:
        profile_mod = load_module('sys_profile', os.path.join(base_dir, 'blueprints', 'profile.py'))
        app.register_blueprint(profile_mod.bp_profile)
        print("[INFO] ✅ profile blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register profile blueprint: {e}")
    try:
        file_approvals_mod = load_module('sys_file_approvals', os.path.join(base_dir, 'blueprints', 'file_approvals.py'))
        app.register_blueprint(file_approvals_mod.bp_file_approvals)
        print("[INFO] ✅ file_approvals blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register file_approvals blueprint: {e}")
    try:
        cabinet_mod = load_module('sys_cabinet', os.path.join(base_dir, 'blueprints', 'cabinet.py'))
        app.register_blueprint(cabinet_mod.bp_cabinet)
        print("[INFO] ✅ cabinet blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register cabinet blueprint: {e}")
    try:
        ai_qa_mod = load_module('sys_ai_qa', os.path.join(base_dir, 'blueprints', 'ai_qa.py'))
        app.register_blueprint(ai_qa_mod.bp_ai_qa)
        print("[INFO] ✅ ai_qa blueprint registered")
    except Exception as e:
        print(f"[ERROR] ❌ Failed to register ai_qa blueprint: {e}")

    # Initialize DB schema and connection pool (best-effort)
    try:
        db_mod = load_module('sys_db_init', os.path.join(base_dir, 'db.py'))
        # 先初始化连接池
        db_mod._init_connection_pool()
        print("[INFO] ✅ Database connection pool initialized")
        # 再初始化schema
        db_mod.init_schema_if_needed()
        print("[INFO] ✅ Database schema initialized")
    except Exception as e:
        print(f"[WARN] ⚠️ Database initialization failed: {e}")

    return app


if __name__ == '__main__':
    import logging
    # 禁用 Werkzeug 的访问日志
    log = logging.getLogger('werkzeug')
    log.setLevel(logging.ERROR)
    
    application = create_app()
    application.run(host='0.0.0.0', port=5002, debug=True)
    # application.run(host='0.0.0.0', port=5002, debug=False, threaded=True)
