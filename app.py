
@app.route('/marketing')
@admin_required
def ai_marketing():
    organization_id = active_organization_id()
    drafts = MarketingContentDraft.query.filter_by(
        organization_id=organization_id,
    ).order_by(MarketingContentDraft.created_at.desc()).limit(50).all()
    pages = FacebookInboxPage.query.filter_by(
        organization_id=organization_id,
    ).order_by(FacebookInboxPage.page_name).all()
    daily_settings = MarketingDailyDraftSettings.query.filter_by(
        organization_id=organization_id,
    ).first()
    daily_runs = MarketingDailyDraftRun.query.filter_by(
        organization_id=organization_id,
    ).order_by(MarketingDailyDraftRun.local_date.desc()).limit(14).all()
    scheduler_available = os.environ.get('CRM_ENABLE_MARKETING_DAILY_SCHEDULER') == '1'
    return render_template(
        'ai_marketing.html', drafts=drafts, pages=pages,
        daily_settings=daily_settings, daily_runs=daily_runs,
        scheduler_available=scheduler_available,
    )


@app.route('/marketing/daily-settings', methods=['POST'])
@admin_required
def ai_marketing_daily_settings():
    organization_id = active_organization_id()
    enabled = request.form.get('enabled') == '1'
    daily_time = (request.form.get('daily_time') or '09:00').strip()
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', daily_time):
        flash('Giờ tạo bản nháp không hợp lệ.', 'warning')
        return redirect(url_for('ai_marketing'))
    settings = MarketingDailyDraftSettings.query.filter_by(