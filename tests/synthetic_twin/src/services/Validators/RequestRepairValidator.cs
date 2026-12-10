namespace Toolshed.Lending.Validators;

public class RequestRepairValidator : AbstractValidator<RequestRepairCommand>
{
    public RequestRepairValidator()
    {
        RuleFor(x => x.Note).NotEmpty().MaximumLength(500).Matches("^[^<>]*$");
    }
}
