import uuid

import app as app_module
from app import (
    FacebookInboxPage,
    MarketingContentDraft,
    app,
    db,
    default_organization_id,
)
from auth_helpers import csrf_token, login_admin


def test_ai_marketing_page_is_admin_only():
    client = login_admin(app.test_client())
    response = client.get('/marketing')
    assert response.status_code == 200
    assert 'Trung tâm AI Marketing' in response.get_data(as_text=True)


def test_ai_marketing_generation_creates_review_only_draft(monkeypatch):
    page_id = f'MARKETING_PAGE_{uuid.uuid4().hex}'
    with app.app_context():
        organization_id = default_organization_id()
        page = FacebookInboxPage(
            organization_id=organization_id,
            page_id=page_id,
            page_name='IHATA Test Page',
        )
        db.session.add(page)
        db.session.commit()

    monkeypatch.setattr(
        app_module,
        'generate_marketing_copy_with_local_ai',
        lambda topic, page_names: (
            'Sơn đá IHATA cho mặt tiền',
            'Bản nháp giới thiệu sản phẩm. #IHATA',
        ),
    )
    try:
        client = login_admin(app.test_client())
        token = csrf_token(client, '/marketing')
        response = client.post(
            '/marketing/drafts/generate',
            data={
                '_csrf_token': token,
                'topic': 'Giới thiệu sơn đá tự nhiên',
                'page_ids': [page_id],
                'scheduled_at': '2027-01-02T09:00',
            },
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert 'Bản nháp giới thiệu sản phẩm' in response.get_data(as_text=True)

        with app.app_context():
            draft = MarketingContentDraft.query.filter_by(
                organization_id=organization_id,
                topic='Giới thiệu sơn đá tự nhiên',
            ).first()
            assert draft is not None
            assert draft.status == 'pending_review'
            assert draft.media_mode == 'hybrid'
            assert draft.target_page_ids == f'["{page_id}"]'
            assert draft.scheduled_at is not None
            draft_id = draft.id

        response = client.post(
            f'/marketing/drafts/{draft_id}/review',
            data={
                '_csrf_token': token,
                'action': 'save',
                'title': 'Tiêu đề đã biên tập',
                'body': 'Nội dung đã được nhân viên duyệt sửa.',
            },
            follow_redirects=True,
        )
        assert response.status_code == 200
        with app.app_context():
            draft = db.session.get(MarketingContentDraft, draft_id)
            assert draft.status == 'pending_review'
            assert draft.title == 'Tiêu đề đã biên tập'
            assert draft.body == 'Nội dung đã được nhân viên duyệt sửa.'

        response = client.post(
            f'/marketing/drafts/{draft_id}/review',
            data={'_csrf_token': token, 'action': 'approve'},
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert 'Đã duyệt · Chưa đăng' in response.get_data(as_text=True)
        with app.app_context():
            draft = db.session.get(MarketingContentDraft, draft_id)
            assert draft.status == 'approved'
            assert draft.reviewed_at is not None
    finally:
        with app.app_context():
            MarketingContentDraft.query.filter_by(
                topic='Giới thiệu sơn đá tự nhiên',
            ).delete(synchronize_session=False)
            FacebookInboxPage.query.filter_by(page_id=page_id).delete(
                synchronize_session=False,
            )
            db.session.commit()


def test_ai_marketing_generation_rejects_more_than_seven_pages():
    page_ids = [f'MARKETING_LIMIT_{uuid.uuid4().hex}' for _ in range(8)]
    with app.app_context():
        organization_id = default_organization_id()
        db.session.add_all([
            FacebookInboxPage(
                organization_id=organization_id,
                page_id=page_id,
                page_name=f'Page {index}',
            )
            for index, page_id in enumerate(page_ids)
        ])
        db.session.commit()
    try:
        client = login_admin(app.test_client())
        token = csrf_token(client, '/marketing')
        response = client.post(
            '/marketing/drafts/generate',
            data={'_csrf_token': token, 'topic': 'Thử giới hạn Page', 'page_ids': page_ids},
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert 'tối đa 7 Fanpage' in response.get_data(as_text=True)
        with app.app_context():
            assert MarketingContentDraft.query.filter_by(
                organization_id=organization_id, topic='Thử giới hạn Page',
            ).count() == 0
    finally:
        with app.app_context():
            FacebookInboxPage.query.filter(FacebookInboxPage.page_id.in_(page_ids)).delete(
                synchronize_session=False,
            )
            db.session.commit()


def test_ai_marketing_draft_cannot_be_reviewed_across_organizations():
    with app.app_context():
        organization_id = default_organization_id()
        other = app_module.Organization(name='Other marketing org', slug=f'mkt-{uuid.uuid4().hex[:12]}')
        db.session.add(other)
        db.session.flush()
        other_id = other.id
        draft = MarketingContentDraft(
            organization_id=other.id,
            title='Private draft',
            topic='Private topic',
            body='Private body',
            target_page_ids='[]',
            status='pending_review',
        )
        db.session.add(draft)
        db.session.commit()
        draft_id = draft.id

    try:
        client = login_admin(app.test_client())
        token = csrf_token(client, '/marketing')
        response = client.post(
            f'/marketing/drafts/{draft_id}/review',
            data={'_csrf_token': token, 'action': 'approve'},
        )
        assert response.status_code == 404
        with app.app_context():
            draft = db.session.get(MarketingContentDraft, draft_id)
            assert draft.status == 'pending_review'
    finally:
        with app.app_context():
            db.session.query(MarketingContentDraft).filter_by(id=draft_id).delete()
            db.session.query(app_module.Organization).filter_by(id=other_id).delete()
            db.session.commit()



def test_marketing_ai_endpoint_rejects_non_local_service(monkeypatch):
    monkeypatch.setenv('CRM_MARKETING_AI_URL', 'https://example.com/api/generate')
    try:
        app_module.generate_marketing_copy_with_local_ai(
            'Giới thiệu sơn đá', ['IHATA'],
        )
        assert False, 'Remote AI endpoint must not be used.'
    except RuntimeError as error:
        assert 'cục bộ' in str(error)


def test_marketing_media_library_and_preview_are_admin_only(tmp_path, monkeypatch):
    media_dir = tmp_path / "IHATA" / "IB24 302" / "Hình ảnh"
    media_dir.mkdir(parents=True)
    media_file = media_dir / "sample.jpg"
    media_file.write_bytes(b"test-image-bytes")
    monkeypatch.setattr(app_module, "configured_media_roots", lambda: [tmp_path])

    client = login_admin(app.test_client())
    response = client.get("/marketing/media/library")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["configured"] is True
    assert payload["count"] == 1
    assert payload["indexed_count"] == 1
    assert payload["root_count"] == 1
    assert payload["root_available"] is True
    assert payload["limit_reached"] is False
    item = payload["items"][0]
    assert item["brand"] == "IHATA"
    assert item["sample_code"] == "IB24 302"

    preview = client.get(
        "/marketing/media/preview",
        query_string={"root": item["root_index"], "path": item["relative_path"]},
    )
    assert preview.status_code == 200
    assert preview.data == b"test-image-bytes"

    invalid = client.get(
        "/marketing/media/preview",
        query_string={"root": item["root_index"], "path": "../outside.jpg"},
    )
    assert invalid.status_code == 404



def test_marketing_draft_persists_only_indexed_media_and_rejects_unknown_paths(tmp_path, monkeypatch):
    media_dir = tmp_path / "IHATA" / "IB24 302" / "Mau son"
    media_dir.mkdir(parents=True)
    media_file = media_dir / "sample.jpg"
    media_file.write_bytes(b"sample")
    monkeypatch.setattr(app_module, "configured_media_roots", lambda: [tmp_path])
    monkeypatch.setattr(
        app_module,
        "generate_marketing_copy_with_local_ai",
        lambda topic, page_names: ("Bài IHATA IB24 302", "Nội dung dựa trên tư liệu đã chọn."),
    )
    page_id = f"MEDIA_PAGE_{uuid.uuid4().hex}"
    with app.app_context():
        organization_id = default_organization_id()
        db.session.add(FacebookInboxPage(
            organization_id=organization_id, page_id=page_id, page_name="IHATA Media Page",
        ))
        db.session.commit()
    try:
        client = login_admin(app.test_client())
        token = csrf_token(client, "/marketing")
        payload = {
            "_csrf_token": token,
            "topic": "Giới thiệu mẫu sơn IHATA IB24 302",
            "page_ids": [page_id],
            "selected_media": __import__("json").dumps([{
                "root_index": 0, "relative_path": "IHATA/IB24 302/Mau son/sample.jpg",
            }]),
        }
        response = client.post("/marketing/drafts/generate", data=payload, follow_redirects=True)
        assert response.status_code == 200
        with app.app_context():
            draft = MarketingContentDraft.query.filter_by(
                organization_id=organization_id, topic=payload["topic"],
            ).first()
            assert draft is not None
            manifest = __import__("json").loads(draft.media_manifest)
            assert len(manifest) == 1
            assert manifest[0]["relative_path"] == "IHATA/IB24 302/Mau son/sample.jpg"
            assert manifest[0]["brand"] == "IHATA"
            draft_id = draft.id

        payload["topic"] = "Giới thiệu mẫu sơn IHATA IB24 302 lần hai"
        payload["selected_media"] = __import__("json").dumps([{
            "root_index": 0, "relative_path": "../outside.jpg",
        }])
        response = client.post("/marketing/drafts/generate", data=payload, follow_redirects=True)
        assert response.status_code == 200
        with app.app_context():
            assert MarketingContentDraft.query.filter_by(
                organization_id=organization_id, topic=payload["topic"],
            ).count() == 0
            db.session.query(MarketingContentDraft).filter_by(id=draft_id).delete()
            db.session.commit()
    finally:
        with app.app_context():
            MarketingContentDraft.query.filter_by(topic="Giới thiệu mẫu sơn IHATA IB24 302").delete(
                synchronize_session=False,
            )
            FacebookInboxPage.query.filter_by(page_id=page_id).delete(synchronize_session=False)
            db.session.commit()



def test_daily_marketing_draft_claim_is_idempotent_and_requires_pages():
    from app import MarketingDailyDraftRun

    with app.app_context():
        organization_id = default_organization_id()
        local_date = app_module.date(2027, 1, 3)
        first = app_module._create_daily_marketing_draft_for_org(
            organization_id, local_date,
        )
        second = app_module._create_daily_marketing_draft_for_org(
            organization_id, local_date,
        )
        assert first is False
        assert second is False
        run = MarketingDailyDraftRun.query.filter_by(
            organization_id=organization_id, local_date=local_date,
        ).one()
        assert run.status == 'skipped'
        assert run.draft_id is None
        assert MarketingContentDraft.query.filter_by(
            organization_id=organization_id,
        ).count() == 0
        db.session.delete(run)
        db.session.commit()



def test_daily_marketing_draft_creates_one_pending_review_draft(monkeypatch):
    from app import MarketingDailyDraftRun

    page_id = f'DAILY_MARKETING_{uuid.uuid4().hex}'
    with app.app_context():
        organization_id = default_organization_id()
        db.session.add(FacebookInboxPage(
            organization_id=organization_id,
            page_id=page_id,
            page_name='IHATA Daily Test Page',
        ))
        db.session.commit()
        local_date = app_module.date(2027, 1, 4)

    monkeypatch.setattr(
        app_module,
        'generate_marketing_copy_with_local_ai',
        lambda topic, page_names: ('Bài tự động IHATA', 'Nội dung chờ duyệt.'),
    )
    try:
        with app.app_context():
            assert app_module._create_daily_marketing_draft_for_org(
                organization_id, local_date,
            ) is True
            assert app_module._create_daily_marketing_draft_for_org(
                organization_id, local_date,
            ) is False
            run = MarketingDailyDraftRun.query.filter_by(
                organization_id=organization_id, local_date=local_date,
            ).one()
            assert run.status == 'created'
            draft = db.session.get(MarketingContentDraft, run.draft_id)
            assert draft.status == 'pending_review'
            assert draft.target_page_ids == f'["{page_id}"]'
            assert MarketingContentDraft.query.filter_by(
                organization_id=organization_id, title='Bài tự động IHATA',
            ).count() == 1
    finally:
        with app.app_context():
            MarketingDailyDraftRun.query.filter_by(
                organization_id=organization_id, local_date=local_date,
            ).delete(synchronize_session=False)
            MarketingContentDraft.query.filter_by(
                organization_id=organization_id, title='Bài tự động IHATA',
            ).delete(synchronize_session=False)
            FacebookInboxPage.query.filter_by(page_id=page_id).delete(
                synchronize_session=False,
            )
            db.session.commit()


def test_daily_marketing_topic_rotates_by_weekday_without_unverified_claims():
    monday = app_module.date(2027, 1, 4)
    tuesday = app_module.date(2027, 1, 5)
    monday_topic = app_module._daily_marketing_topic_for_date(monday)
    assert monday_topic == app_module._daily_marketing_topic_for_date(monday)
    assert 'Kiến thức về sơn đá tự nhiên' in monday_topic
    assert 'Cảm hứng kiến trúc mặt tiền' in app_module._daily_marketing_topic_for_date(tuesday)
    assert 'không tự nêu giá, khuyến mãi' in monday_topic
    assert 'không tự tạo chứng nhận' not in monday_topic



def test_daily_marketing_draft_automatically_queues_creative_agent_job(monkeypatch):
    page_id = f'DAILY_AGENT_PAGE_{uuid.uuid4().hex}'
    with app.app_context():
        organization_id = default_organization_id()
        db.session.add(FacebookInboxPage(
            organization_id=organization_id,
            page_id=page_id,
            page_name='IHATA Daily Agent Test',
        ))
        db.session.commit()

    monkeypatch.setattr(
        app_module,
        'generate_marketing_copy_with_local_ai',
        lambda topic, page_names: (
            'Bài marketing tự động ' + page_id[-8:],
            'Nội dung bản nháp chờ duyệt.',
        ),
    )
    try:
        from datetime import date
        with app.app_context():
            created = app_module._create_daily_marketing_draft_for_org(
                organization_id, date(2027, 1, 4),
            )
            assert created is True
        with app.app_context():
            draft = MarketingContentDraft.query.filter_by(
                organization_id=organization_id,
                title='Bài marketing tự động ' + page_id[-8:],
            ).first()
            assert draft is not None
            jobs = app_module.CreativeAgentJob.query.filter_by(
                organization_id=organization_id, draft_id=draft.id,
            ).all()
            assert jobs
            assert any(
                job.status == 'queued'
                and job.brand in {'IHATA', 'ROSAROCK'}
                and job.size == 512
                and job.steps == 20
                for job in jobs
            )
            assert draft.status == 'pending_review'
    finally:
        with app.app_context():
            draft = MarketingContentDraft.query.filter_by(
                organization_id=organization_id,
                title='Bài marketing tự động ' + page_id[-8:],
            ).first()
            if draft is not None:
                app_module.CreativeAgentJob.query.filter_by(
                    organization_id=organization_id, draft_id=draft.id,
                ).delete(synchronize_session=False)
                db.session.delete(draft)
            FacebookInboxPage.query.filter_by(page_id=page_id).delete(
                synchronize_session=False,
            )
            from datetime import date
            app_module.MarketingDailyDraftRun.query.filter_by(
                organization_id=organization_id, local_date=date(2027, 1, 4),
            ).delete(synchronize_session=False)
            db.session.commit()



def test_daily_marketing_auto_approval_is_opt_in(monkeypatch):
    from datetime import date
    page_id = f'DAILY_AUTO_APPROVE_{uuid.uuid4().hex}'
    with app.app_context():
        organization_id = default_organization_id()
        db.session.add(FacebookInboxPage(
            organization_id=organization_id,
            page_id=page_id,
            page_name='ROSAROCK Daily Test',
        ))
        settings = app_module.MarketingDailyDraftSettings.query.filter_by(
            organization_id=organization_id,
        ).first()
        if settings is None:
            settings = app_module.MarketingDailyDraftSettings(
                organization_id=organization_id, enabled=True, auto_approve=True,
            )
            db.session.add(settings)
        else:
            settings.auto_approve = True
        db.session.commit()

    monkeypatch.setattr(
        app_module, 'generate_marketing_copy_with_local_ai',
        lambda topic, page_names: ('Bài tự duyệt ' + page_id[-8:], 'Nội dung đã tạo tự động.'),
    )
    run_date = date(2027, 1, 5)
    try:
        with app.app_context():
            assert app_module._create_daily_marketing_draft_for_org(organization_id, run_date)
        with app.app_context():
            draft = MarketingContentDraft.query.filter_by(
                organization_id=organization_id, title='Bài tự duyệt ' + page_id[-8:],
            ).one()
            assert draft.status == 'approved'
            assert draft.reviewed_at is not None
            jobs = app_module.CreativeAgentJob.query.filter_by(
                organization_id=organization_id, draft_id=draft.id,
            ).all()
            assert jobs
            assert any(job.status == 'queued' for job in jobs)
    finally:
        with app.app_context():
            draft = MarketingContentDraft.query.filter_by(
                organization_id=organization_id, title='Bài tự duyệt ' + page_id[-8:],
            ).first()
            if draft:
                app_module.CreativeAgentJob.query.filter_by(
                    organization_id=organization_id, draft_id=draft.id,
                ).delete(synchronize_session=False)
                db.session.delete(draft)
            app_module.MarketingDailyDraftRun.query.filter_by(
                organization_id=organization_id, local_date=run_date,
            ).delete(synchronize_session=False)
            app_module.MarketingDailyDraftSettings.query.filter_by(
                organization_id=organization_id,
            ).update({'auto_approve': False})
            FacebookInboxPage.query.filter_by(page_id=page_id).delete(
                synchronize_session=False,
            )
            db.session.commit()
