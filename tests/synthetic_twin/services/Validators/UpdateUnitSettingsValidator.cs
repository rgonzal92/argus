namespace Atlas.DeviceService.Validators;

public class UpdateUnitSettingsValidator : AbstractValidator<UpdateUnitSettingsCommand>
{
    public UpdateUnitSettingsValidator()
    {
        RuleFor(x => x.AirflowLimit).InclusiveBetween(20, 200);
        RuleFor(x => x.FanSpeed).GreaterThan(0).LessThanOrEqualTo(100);
        RuleFor(x => x.UnitId).NotEmpty();
    }
}
