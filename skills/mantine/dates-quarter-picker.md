# QuarterPicker
Package: @mantine/dates
Import: import { QuarterPicker } from '@mantine/dates';
Description: Inline quarter, multiple quarters and quarters range picker

## Usage

`QuarterPicker` works the same way as [MonthPicker](https://mantine.dev/llms/dates-month-picker.md), but with quarters
instead of months. The value is a date string in `YYYY-MM-DD` format that points to the first day
of the selected quarter, for example `2026-04-01` for Q2 2026. Use `getQuarterStart` exported from
`@mantine/dates` to get the first day of the quarter for any date:



## Props

**QuarterPicker props**

| Prop | Type | Default | Description |
|------|------|---------|-------------|
| allowDeselect | boolean | - | Determines whether user can deselect the date by clicking on selected item, applicable only when type="default" |
| allowSingleDateInRange | boolean | - | Determines whether a single day can be selected as range, applicable only when type="range" |
| ariaLabels | QuarterPickerAriaLabels | - | `aria-label` attributes for controls on different levels |
| columnsToScroll | number | - | Number of columns to scroll with next/prev buttons, same as `numberOfColumns` if not set explicitly |
| date | string \| Date | - | Displayed date in controlled mode |
| decadeLabelFormat | string \| ((startOfDecade: string, endOfDecade: string) => ReactNode) | - | `dayjs` format for decade label or a function that returns decade label based on the date value |
| defaultDate | string \| Date | - | Initial displayed date in uncontrolled mode |
| defaultLevel | QuarterPickerLevel | - | Initial displayed level (uncontrolled) |
| defaultValue | DateValue \| DatesRangeValue<DateValue> \| DateValue[] | - | Default value for uncontrolled component |
| fullWidth | boolean | - | Determines whether the picker should take the full width of its container |
| getQuarterControlProps | (date: string) => Partial<PickerControlProps> & DataAttributes | - | Passes props down to quarter picker control |
| getYearControlProps | (date: string) => Partial<PickerControlProps> & DataAttributes | - | Passes props down to year picker control based on date |
| headerControlsOrder | ("next" \| "previous" \| "level")[] | - | Controls order |
| level | QuarterPickerLevel | - | Current displayed level (controlled) |
| locale | string | - | Dayjs locale, defaults to value defined in DatesProvider |
| maxDate | string \| Date | - | Maximum possible date in `YYYY-MM-DD` format or Date object |
| maxLevel | QuarterPickerLevel | - | Max level that user can go up to |
| minDate | string \| Date | - | Minimum possible date in `YYYY-MM-DD` format or Date object |
| nextIcon | React.ReactNode | - | Change next icon |
| nextLabel | string | - | Next button `aria-label` |
| numberOfColumns | number | - | Number of columns displayed next to each other |
| onChange | (value: DatePickerValue<Type, string>) => void | - | Called when value changes |
| onDateChange | (date: string) => void | - | Called when date changes |
| onLevelChange | (level: QuarterPickerLevel) => void | - | Called when level changes |

More props (full table at the end of this document): onNextDecade, onNextYear, onPreviousDecade, onPreviousYear, onQuarterMouseEnter, onQuarterSelect, onYearMouseEnter, onYearSelect, presets, previousIcon, previousLabel, quartersListFormat, size, type, value, withCellSpacing, withNativeLevelSelect, yearLabelFormat, yearsListFormat, yearsSelectRange, QuarterPicker.Input.allowDeselect, QuarterPicker.Input.allowSingleDateInRange, QuarterPicker.Input.ariaLabels, QuarterPicker.Input.clearButtonProps, QuarterPicker.Input.clearSectionMode, QuarterPicker.Input.clearable, QuarterPicker.Input.closeOnChange, QuarterPicker.Input.columnsToScroll, QuarterPicker.Input.date, QuarterPicker.Input.decadeLabelFormat, QuarterPicker.Input.defaultDate, QuarterPicker.Input.defaultLevel, QuarterPicker.Input.defaultValue, QuarterPicker.Input.description, QuarterPicker.Input.descriptionProps, QuarterPicker.Input.disabled, QuarterPicker.Input.dropdownType, QuarterPicker.Input.error, QuarterPicker.Input.errorProps, QuarterPicker.Input.fullWidth, QuarterPicker.Input.getQuarterControlProps, QuarterPicker.Input.getYearControlProps, QuarterPicker.Input.headerControlsOrder, QuarterPicker.Input.inputContainer, QuarterPicker.Input.inputSize, QuarterPicker.Input.inputWrapperOrder, QuarterPicker.Input.label, QuarterPicker.Input.labelProps, QuarterPicker.Input.labelSeparator, QuarterPicker.Input.leftSection, QuarterPicker.Input.leftSectionPointerEvents, QuarterPicker.Input.leftSectionProps, QuarterPicker.Input.leftSectionWidth, QuarterPicker.Input.level, QuarterPicker.Input.loaderProps, QuarterPicker.Input.loading, QuarterPicker.Input.loadingPosition, QuarterPicker.Input.locale, QuarterPicker.Input.maxDate, QuarterPicker.Input.maxLevel, QuarterPicker.Input.minDate, QuarterPicker.Input.modalProps, QuarterPicker.Input.nextIcon, QuarterPicker.Input.nextLabel, QuarterPicker.Input.numberOfColumns, QuarterPicker.Input.onChange, QuarterPicker.Input.onDateChange, QuarterPicker.Input.onDropdownClose, QuarterPicker.Input.onLevelChange, QuarterPicker.Input.onNextDecade, QuarterPicker.Input.onNextYear, QuarterPicker.Input.onPreviousDecade, QuarterPicker.Input.onPreviousYear, QuarterPicker.Input.onQuarterMouseEnter, QuarterPicker.Input.onYearMouseEnter, QuarterPicker.Input.onYearSelect, QuarterPicker.Input.placeholder, QuarterPicker.Input.pointer, QuarterPicker.Input.popoverProps, QuarterPicker.Input.presets, QuarterPicker.Input.previousIcon, QuarterPicker.Input.previousLabel, QuarterPicker.Input.quartersListFormat, QuarterPicker.Input.radius, QuarterPicker.Input.readOnly, QuarterPicker.Input.required, QuarterPicker.Input.rightSection, QuarterPicker.Input.rightSectionPointerEvents, QuarterPicker.Input.rightSectionProps, QuarterPicker.Input.rightSectionWidth, QuarterPicker.Input.size, QuarterPicker.Input.sortDates, QuarterPicker.Input.success, QuarterPicker.Input.successProps, QuarterPicker.Input.type, QuarterPicker.Input.value, QuarterPicker.Input.valueFormat, QuarterPicker.Input.valueFormatter, QuarterPicker.Input.withAsterisk, QuarterPicker.Input.withCellSpacing, QuarterPicker.Input.withErrorStyles, QuarterPicker.Input.withNativeLevelSelect, QuarterPicker.Input.withSuccessStyles, QuarterPicker.Input.wrapperProps, QuarterPicker.Input.yearLabelFormat, QuarterPicker.Input.yearsListFormat, QuarterPicker.Input.yearsSelectRange

## Allow deselect

Set `allowDeselect` to allow users to deselect the currently selected quarter by clicking on it.
`allowDeselect` is disregarded when the `type` prop is `range` or `multiple`. When a quarter is
deselected, `onChange` is called with `null`.



## Multiple quarters

Set `type="multiple"` to allow users to pick multiple quarters:



## Quarters range

Set `type="range"` to allow users to pick a quarters range. The value is a tuple of the first day of
the first quarter and the first day of the last quarter:



## Single quarter in range

By default, it is not allowed to select a single quarter as a range – when the user clicks the same quarter a second time, it is deselected.
To change this behavior, set the `allowSingleDateInRange` prop. `allowSingleDateInRange` is ignored when the
`type` prop is not `range`.



## Presets

Use the `presets` prop to add custom quarter presets. Presets are displayed next to the calendar.
Any date inside the quarter can be used as a preset value.

```tsx
import dayjs from 'dayjs';
import quarterOfYear from 'dayjs/plugin/quarterOfYear';
import { QuarterPicker } from '@mantine/dates';

dayjs.extend(quarterOfYear);

function Demo() {
  return (
    <QuarterPicker
      presets={[
        { value: dayjs().startOf('quarter').format('YYYY-MM-DD'), label: 'This quarter' },
        { value: dayjs().add(1, 'quarter').startOf('quarter').format('YYYY-MM-DD'), label: 'Next quarter' },
        { value: dayjs().subtract(1, 'quarter').startOf('quarter').format('YYYY-MM-DD'), label: 'Last quarter' },
        { value: dayjs().add(1, 'year').startOf('year').format('YYYY-MM-DD'), label: 'Q1 next year' },
      ]}
    />
  );
}
```


`@mantine/dates` registers the [dayjs quarterOfYear and advancedFormat plugins](https://day.js.org/docs/en/plugin/quarter-of-year):
you can use `dayjs().startOf('quarter')` and the `Q` format token. To use the `quarter` unit with TypeScript,
extend dayjs with the `quarterOfYear` plugin in your code, as shown in the demo above.

To use `presets` with `type="range"`, define the value as a tuple of two dates:

```tsx
import dayjs from 'dayjs';
import quarterOfYear from 'dayjs/plugin/quarterOfYear';
import { useState } from 'react';
import { QuarterPicker } from '@mantine/dates';

dayjs.extend(quarterOfYear);

function Demo() {
  const [value, setValue] = useState<[string | null, string | null]>([null, null]);
  return (
    <QuarterPicker
      type="range"
      value={value}
      onChange={setValue}
      presets={[
        {
          value: [dayjs().startOf('year').format('YYYY-MM-DD'), dayjs().startOf('quarter').format('YYYY-MM-DD')],
          label: 'Year to date',
        },
        {
          value: [dayjs().startOf('year').format('YYYY-MM-DD'), dayjs().startOf('year').add(9, 'month').format('YYYY-MM-DD')],
          label: 'This year',
        },
        {
          value: [dayjs().subtract(1, 'year').startOf('year').format('YYYY-MM-DD'), dayjs().subtract(1, 'year').startOf('year').add(9, 'month').format('YYYY-MM-DD')],
          label: 'Last year',
        },
        {
          value: [dayjs().startOf('quarter').format('YYYY-MM-DD'), dayjs().add(1, 'quarter').startOf('quarter').format('YYYY-MM-DD')],
          label: 'Next two quarters',
        },
      ]}
    />
  );
}
```


## Default date

Use the `defaultDate` prop to set the date value that will be used to determine which year should be displayed initially.
Only the year part of the value is used. Note that if you set the `date` prop, then the `defaultDate` value will be ignored.

```tsx
import { QuarterPicker } from '@mantine/dates';

function Demo() {
  return <QuarterPicker defaultDate="2015-01-01" />;
}
```


## Min and max date

Set the `minDate` and `maxDate` props to define minimum and maximum dates. Quarters that end before `minDate`
or start after `maxDate` are disabled. If the previous/next year is not available, then the corresponding control will be disabled.

```tsx
import { useState } from 'react';
import { QuarterPicker } from '@mantine/dates';

function Demo() {
  const [value, setValue] = useState<string | null>(null);
  return (
    <QuarterPicker
      value={value}
      onChange={setValue}
      defaultDate="2026-01-01"
      minDate="2026-04-01"
      maxDate="2027-07-01"
    />
  );
}
```


## Add props to year and quarter control

You can add props to year and quarter controls with the `getYearControlProps` and `getQuarterControlProps` functions. Both functions accept a date as a single argument,
and props returned from the function will be added to the year/quarter control. For example, it can be used to disable a specific
control or add styles:

```tsx
import dayjs from 'dayjs';
import { QuarterPicker } from '@mantine/dates';

function Demo() {
  return (
    <QuarterPicker
      getYearControlProps={(date) => {
        if (dayjs(date).year() === new Date().getFullYear()) {
          return { style: { color: 'var(--mantine-color-blue-filled)', fontWeight: 700 } };
        }
        if (dayjs(date).year() === new Date().getFullYear() + 1) {
          return { disabled: true };
        }
        return {};
      }}
      getQuarterControlProps={(date) => {
        if (dayjs(date).month() === 3) {
          return { style: { color: 'var(--mantine-color-blue-filled)', fontWeight: 700 } };
        }
        if (dayjs(date).month() === 9) {
          return { disabled: true };
        }
        return {};
      }}
    />
  );
}
```


## Number of columns

Set the `numberOfColumns` prop to define the number of pickers that will be rendered side by side:



## Max level

To disallow users from going to the decade level, set `maxLevel="year"`:

```tsx
import { QuarterPicker } from '@mantine/dates';

function Demo() {
  return <QuarterPicker maxLevel="year" />;
}
```


## Full width

Set the `fullWidth` prop to make the quarter picker stretch to fill 100% of its parent container width:

```tsx
import { QuarterPicker } from '@mantine/dates';

function Demo() {
  return <QuarterPicker fullWidth />;
}
```


## Size



## Change year and quarter controls format

Use the `yearsListFormat` and `quartersListFormat` props to change the [dayjs format](https://day.js.org/docs/en/display/format) of year/quarter controls:

```tsx
import { QuarterPicker } from '@mantine/dates';

function Demo() {
  return <QuarterPicker quartersListFormat="[Quarter] Q" yearsListFormat="YY" />;
}
```


## Change label format

Use `decadeLabelFormat` and `yearLabelFormat` to change the [dayjs format](https://day.js.org/docs/en/display/format) of the decade/year label:

```tsx
import { QuarterPicker } from '@mantine/dates';

function Demo() {
  return <QuarterPicker yearLabelFormat="YYYY [year]" decadeLabelFormat="YY" />;
}
```


## Localization

Usually it is better to specify the `@mantine/dates` package locale in [DatesProvider](https://mantine.dev/llms/dates-getting-started.md),
but you can also override the locale per component:

```tsx
import 'dayjs/locale/ru';
import { QuarterPicker } from '@mantine/dates';

function Demo() {
  return <QuarterPicker locale="ru" />;
}
```


## Native level select

Set the `withNativeLevelSelect` prop to replace the calendar header level button with a native `<select>` element:

```tsx
import { QuarterPicker } from '@mantine/dates';

function Demo() {
  return <QuarterPicker withNativeLevelSelect />;
}
```


## Accessibility

### Aria labels

Set the `ariaLabels` prop to specify `aria-label` attributes for next/previous controls:

```tsx
import { QuarterPicker } from '@mantine/dates';

function Demo() {
  return (
    <QuarterPicker
      ariaLabels={{
        nextDecade: 'Next decade',
        previousDecade: 'Previous decade',
        nextYear: 'Next year',
        previousYear: 'Previous year',
        yearLevelControl: 'Change to decade view',
      }}
    />
  );
}
```

### Year/quarter control aria-label

Use `getYearControlProps`/`getQuarterControlProps` to customize the `aria-label` attribute:

```tsx
import dayjs from 'dayjs';
import { QuarterPicker } from '@mantine/dates';

function Demo() {
  return (
    <QuarterPicker
      getYearControlProps={(date) => ({
        'aria-label': `Select year ${dayjs(date).year()}`,
      })}
      getQuarterControlProps={(date) => ({
        'aria-label': `Select ${dayjs(date).format('[Q]Q YYYY')}`,
      })}
    />
  );
}
```

### Keyboard interactions

Note that the following events will only trigger if focus is on a quarter control.
When arrow navigation reaches the edge of the grid, the calendar switches to the
previous/next year and focuses the corresponding quarter.

When `presets` are used, only one preset button is in the tab order. With focus on a preset,
`ArrowDown` and `ArrowUp` move focus between presets without selecting them, `Enter` or `Space`
selects the focused preset, and `Tab` moves focus to the calendar.

When the level is changed with the keyboard (for example, `Enter` on the year label), focus
moves to the label of the new level or to the grid control in the tab order if the new level
does not have a clickable label.


#### Styles API

QuarterPicker component supports Styles API. With Styles API, you can customize styles of any inner element. Follow the documentation to learn how to use CSS modules, CSS variables and inline styles to get full control over component styles.

**QuarterPicker selectors**

| Selector | Static selector | Description |
|----------|----------------|-------------|
| calendarHeader | .mantine-QuarterPicker-calendarHeader | Calendar header root element |
| calendarHeaderControl | .mantine-QuarterPicker-calendarHeaderControl | Previous/next calendar header controls |
| calendarHeaderControlIcon | .mantine-QuarterPicker-calendarHeaderControlIcon | Icon of previous/next calendar header controls |
| calendarHeaderLevel | .mantine-QuarterPicker-calendarHeaderLevel | Level control (changes levels when clicked, month -> year -> decade) |
| levelsGroup | .mantine-QuarterPicker-levelsGroup | Group of quarter levels |
| yearsList | .mantine-QuarterPicker-yearsList | Years list table element |
| yearsListRow | .mantine-QuarterPicker-yearsListRow | Years list row element |
| yearsListCell | .mantine-QuarterPicker-yearsListCell | Years list cell element |
| yearsListControl | .mantine-QuarterPicker-yearsListControl | Button used to pick months and years |
| quartersList | .mantine-QuarterPicker-quartersList | Quarters list table element |
| quartersListRow | .mantine-QuarterPicker-quartersListRow | Quarters list row element |
| quartersListCell | .mantine-QuarterPicker-quartersListCell | Quarters list cell element |
| quartersListControl | .mantine-QuarterPicker-quartersListControl | Button used to pick quarters |
| quarterPickerRoot | .mantine-QuarterPicker-quarterPickerRoot | Quarter picker root element, contains calendar and presets |
| presetsList | .mantine-QuarterPicker-presetsList | Presets wrapper element |
| presetButton | .mantine-QuarterPicker-presetButton | Preset button |

**QuarterPicker CSS variables**

| Selector | Variable | Description |
|----------|----------|-------------|
| quarterPickerRoot | --preset-font-size | Controls font size of preset buttons |

**QuarterPickerinput selectors**

| Selector | Static selector | Description |
|----------|----------------|-------------|
| calendarHeader | .mantine-QuarterPickerinput-calendarHeader | Calendar header root element |
| calendarHeaderControl | .mantine-QuarterPickerinput-calendarHeaderControl | Previous/next calendar header controls |
| calendarHeaderControlIcon | .mantine-QuarterPickerinput-calendarHeaderControlIcon | Icon of previous/next calendar header controls |
| calendarHeaderLevel | .mantine-QuarterPickerinput-calendarHeaderLevel | Level control (changes levels when clicked, month -> year -> decade) |
| levelsGroup | .mantine-QuarterPickerinput-levelsGroup | Group of quarter levels |
| yearsList | .mantine-QuarterPickerinput-yearsList | Years list table element |
| yearsListRow | .mantine-QuarterPickerinput-yearsListRow | Years list row element |
| yearsListCell | .mantine-QuarterPickerinput-yearsListCell | Years list cell element |
| yearsListControl | .mantine-QuarterPickerinput-yearsListControl | Button used to pick months and years |
| quartersList | .mantine-QuarterPickerinput-quartersList | Quarters list table element |
| quartersListRow | .mantine-QuarterPickerinput-quartersListRow | Quarters list row element |
| quartersListCell | .mantine-QuarterPickerinput-quartersListCell | Quarters list cell element |
| quartersListControl | .mantine-QuarterPickerinput-quartersListControl | Button used to pick quarters |
| quarterPickerRoot | .mantine-QuarterPickerinput-quarterPickerRoot | Quarter picker root element, contains calendar and presets |
| presetsList | .mantine-QuarterPickerinput-presetsList | Presets wrapper element |
| presetButton | .mantine-QuarterPickerinput-presetButton | Preset button |
| placeholder | .mantine-QuarterPickerinput-placeholder | Placeholder element |
#### Props

**QuarterPicker props**

| Prop | Type | Default | Description |
|------|------|---------|-------------|
| allowDeselect | boolean | - | Determines whether user can deselect the date by clicking on selected item, applicable only when type="default" |
| allowSingleDateInRange | boolean | - | Determines whether a single day can be selected as range, applicable only when type="range" |
| ariaLabels | QuarterPickerAriaLabels | - | `aria-label` attributes for controls on different levels |
| columnsToScroll | number | - | Number of columns to scroll with next/prev buttons, same as `numberOfColumns` if not set explicitly |
| date | string \| Date | - | Displayed date in controlled mode |
| decadeLabelFormat | string \| ((startOfDecade: string, endOfDecade: string) => ReactNode) | - | `dayjs` format for decade label or a function that returns decade label based on the date value |
| defaultDate | string \| Date | - | Initial displayed date in uncontrolled mode |
| defaultLevel | QuarterPickerLevel | - | Initial displayed level (uncontrolled) |
| defaultValue | DateValue \| DatesRangeValue<DateValue> \| DateValue[] | - | Default value for uncontrolled component |
| fullWidth | boolean | - | Determines whether the picker should take the full width of its container |
| getQuarterControlProps | (date: string) => Partial<PickerControlProps> & DataAttributes | - | Passes props down to quarter picker control |
| getYearControlProps | (date: string) => Partial<PickerControlProps> & DataAttributes | - | Passes props down to year picker control based on date |
| headerControlsOrder | ("next" \| "previous" \| "level")[] | - | Controls order |
| level | QuarterPickerLevel | - | Current displayed level (controlled) |
| locale | string | - | Dayjs locale, defaults to value defined in DatesProvider |
| maxDate | string \| Date | - | Maximum possible date in `YYYY-MM-DD` format or Date object |
| maxLevel | QuarterPickerLevel | - | Max level that user can go up to |
| minDate | string \| Date | - | Minimum possible date in `YYYY-MM-DD` format or Date object |
| nextIcon | React.ReactNode | - | Change next icon |
| nextLabel | string | - | Next button `aria-label` |
| numberOfColumns | number | - | Number of columns displayed next to each other |
| onChange | (value: DatePickerValue<Type, string>) => void | - | Called when value changes |
| onDateChange | (date: string) => void | - | Called when date changes |
| onLevelChange | (level: QuarterPickerLevel) => void | - | Called when level changes |
| onNextDecade | (date: string) => void | - | Called when the next decade button is clicked |
| onNextYear | (date: string) => void | - | Called when the next year button is clicked |
| onPreviousDecade | (date: string) => void | - | Called when the previous decade button is clicked |
| onPreviousYear | (date: string) => void | - | Called when the previous year button is clicked |
| onQuarterMouseEnter | (event: MouseEvent<HTMLButtonElement, MouseEvent>, date: string) => void | - | Called when mouse enters quarter control |
| onQuarterSelect | (date: string) => void | - | Called when quarter is selected |
| onYearMouseEnter | (event: MouseEvent<HTMLButtonElement, MouseEvent>, date: string) => void | - | Called when mouse enters year control |
| onYearSelect | (date: string) => void | - | Called when user selects year on decade level |
| presets | QuarterPickerPreset<Type>[] | - | Predefined values to pick from |
| previousIcon | React.ReactNode | - | Change previous icon |
| previousLabel | string | - | Previous button `aria-label` |
| quartersListFormat | string \| ((date: string) => string) | - | `dayjs` format for quarters list or a function that returns quarter label based on the date value |
| size | MantineSize | - | Component size |
| type | "range" \| "multiple" \| "default" | - | Picker type: range, multiple or default |
| value | DateValue \| DatesRangeValue<DateValue> \| DateValue[] | - | Value for controlled component |
| withCellSpacing | boolean | - | Determines whether controls should be separated |
| withNativeLevelSelect | boolean | - | Determines whether level select controls should be rendered as native `<select>` elements |
| yearLabelFormat | string \| ((date: string) => string) | - | dayjs label format to display year label or a function that returns year label based on year value |
| yearsListFormat | string \| ((date: string) => string) | - | `dayjs` format for years list or a function that returns year label based on the date value |
| yearsSelectRange | [number, number] | - | Year range for native level select, tuple of `[startYear, endYear]` |

**QuarterPicker.Input props**

| Prop | Type | Default | Description |
|------|------|---------|-------------|
| allowDeselect | boolean | - | Determines whether user can deselect the date by clicking on selected item, applicable only when type="default" |
| allowSingleDateInRange | boolean | - | Determines whether a single day can be selected as range, applicable only when type="range" |
| ariaLabels | QuarterPickerAriaLabels | - | `aria-label` attributes for controls on different levels |
| clearButtonProps | React.ComponentProps<"button"> | - | Props passed down to the clear button |
| clearSectionMode | ClearSectionMode | - | Determines how the clear button and rightSection are rendered |
| clearable | boolean | - | If set, clear button is displayed in the `rightSection` when the component has value. Ignored if `rightSection` prop is set. |
| closeOnChange | boolean | - | Determines whether the dropdown is closed when date is selected, not applicable with `type="multiple"` |
| columnsToScroll | number | - | Number of columns to scroll with next/prev buttons, same as `numberOfColumns` if not set explicitly |
| date | string \| Date | - | Displayed date in controlled mode |
| decadeLabelFormat | string \| ((startOfDecade: string, endOfDecade: string) => ReactNode) | - | `dayjs` format for decade label or a function that returns decade label based on the date value |
| defaultDate | string \| Date | - | Initial displayed date in uncontrolled mode |
| defaultLevel | QuarterPickerLevel | - | Initial displayed level (uncontrolled) |
| defaultValue | DateValue \| DatesRangeValue<DateValue> \| DateValue[] | - | Default value for uncontrolled component |
| description | React.ReactNode | - | Contents of `Input.Description` component. If not set, description is not displayed. |
| descriptionProps | InputDescriptionProps & DataAttributes & PlaceholderPolymorphicProps | - | Props passed down to the `Input.Description` component |
| disabled | boolean | - | Sets `disabled` attribute on the `input` element |
| dropdownType | "popover" \| "modal" | - | Type of the dropdown |
| error | React.ReactNode | - | Contents of `Input.Error` component. If not set, error is not displayed. |
| errorProps | InputErrorProps & DataAttributes & PlaceholderPolymorphicProps | - | Props passed down to the `Input.Error` component |
| fullWidth | boolean | - | Determines whether the picker should take the full width of its container |
| getQuarterControlProps | (date: string) => Partial<PickerControlProps> & DataAttributes | - | Passes props down to quarter picker control |
| getYearControlProps | (date: string) => Partial<PickerControlProps> & DataAttributes | - | Passes props down to year picker control based on date |
| headerControlsOrder | ("next" \| "previous" \| "level")[] | - | Controls order |
| inputContainer | (children: ReactNode) => ReactNode | - | Render function to wrap the input element. Useful for adding tooltips, popovers, or other wrappers around the input. |
| inputSize | string | - | HTML `size` attribute for the input element (number of visible characters) |
| inputWrapperOrder | ("input" \| "label" \| "description" \| "error")[] | - | Controls order and visibility of wrapper elements. Only elements included in this array will be rendered. |
| label | React.ReactNode | - | Contents of `Input.Label` component. If not set, label is not displayed. |
| labelProps | InputLabelProps & DataAttributes & PlaceholderPolymorphicProps | - | Props passed down to the `Input.Label` component |
| labelSeparator | string | - | Separator between range value |
| leftSection | React.ReactNode | - | Content section displayed on the left side of the input |
| leftSectionPointerEvents | React.CSSProperties["pointerEvents"] | - | Sets `pointer-events` styles on the `leftSection` element. Use `'all'` when section contains interactive elements (buttons, links). |
| leftSectionProps | React.ComponentProps<"div"> | - | Props passed down to the `leftSection` element |
| leftSectionWidth | React.CSSProperties["width"] | - | Left section width, used to set `width` of the section and input `padding-left`, by default equals to the input height |
| level | QuarterPickerLevel | - | Current displayed level (controlled) |
| loaderProps | LoaderProps | - | Props passed down to the `Loader` component displayed when `loading` prop is set |
| loading | boolean | - | Displays loading indicator in the left or right section |
| loadingPosition | "left" \| "right" | - | Position of the loading indicator |
| locale | string | - | Dayjs locale, defaults to value defined in DatesProvider |
| maxDate | string \| Date | - | Maximum possible date in `YYYY-MM-DD` format or Date object |
| maxLevel | QuarterPickerLevel | - | Max level that user can go up to |
| minDate | string \| Date | - | Minimum possible date in `YYYY-MM-DD` format or Date object |
| modalProps | Partial<Omit<ModalProps, "children">> | - | Props passed down to `Modal` component |
| nextIcon | React.ReactNode | - | Change next icon |
| nextLabel | string | - | Next button `aria-label` |
| numberOfColumns | number | - | Number of columns displayed next to each other |
| onChange | (value: DatePickerValue<Type, string>) => void | - | Called when value changes |
| onDateChange | (date: string) => void | - | Called when date changes |
| onDropdownClose | () => void | - | Called when the dropdown is closed |
| onLevelChange | (level: QuarterPickerLevel) => void | - | Called when level changes |
| onNextDecade | (date: string) => void | - | Called when the next decade button is clicked |
| onNextYear | (date: string) => void | - | Called when the next year button is clicked |
| onPreviousDecade | (date: string) => void | - | Called when the previous decade button is clicked |
| onPreviousYear | (date: string) => void | - | Called when the previous year button is clicked |
| onQuarterMouseEnter | (event: MouseEvent<HTMLButtonElement, MouseEvent>, date: string) => void | - | Called when mouse enters quarter control |
| onYearMouseEnter | (event: MouseEvent<HTMLButtonElement, MouseEvent>, date: string) => void | - | Called when mouse enters year control |
| onYearSelect | (date: string) => void | - | Called when user selects year on decade level |
| placeholder | string | - | Input placeholder |
| pointer | boolean | - | Determines whether the input should use the theme cursor type. Use when input acts as a button-like trigger (e.g., `component="button"` for Select/DatePicker). |
| popoverProps | Partial<Omit<PopoverProps, "children">> | - | Props passed down to `Popover` component |
| presets | QuarterPickerPreset<Type>[] | - | Predefined values to pick from |
| previousIcon | React.ReactNode | - | Change previous icon |
| previousLabel | string | - | Previous button `aria-label` |
| quartersListFormat | string \| ((date: string) => string) | - | `dayjs` format for quarters list or a function that returns quarter label based on the date value |
| radius | MantineRadius \| number | - | Key of `theme.radius` or any valid CSS value to set `border-radius`, numbers are converted to rem |
| readOnly | boolean | - | If set, the component value cannot be changed by the user |
| required | boolean | - | Adds required attribute to the input and a red asterisk on the right side of label |
| rightSection | React.ReactNode | - | Content section displayed on the right side of the input |
| rightSectionPointerEvents | React.CSSProperties["pointerEvents"] | - | Sets `pointer-events` styles on the `rightSection` element. Use `'all'` when section contains interactive elements (buttons, links). |
| rightSectionProps | React.ComponentProps<"div"> | - | Props passed down to the `rightSection` element |
| rightSectionWidth | React.CSSProperties["width"] | - | Right section width, used to set `width` of the section and input `padding-right`, by default equals to the input height |
| size | MantineSize | - | Component size |
| sortDates | boolean | - | Determines whether dates values should be sorted before `onChange` call, only applicable with type="multiple" |
| success | React.ReactNode | - | Contents of `Input.Success` component. If not set, success is not displayed. |
| successProps | InputSuccessProps & DataAttributes & PlaceholderPolymorphicProps | - | Props passed down to the `Input.Success` component |
| type | "range" \| "multiple" \| "default" | - | Picker type: range, multiple or default |
| value | DateValue \| DatesRangeValue<DateValue> \| DateValue[] | - | Value for controlled component |
| valueFormat | string | - | `dayjs` format for input value |
| valueFormatter | DateFormatter | - | A function to format selected dates values into a string. By default, date is formatted based on the input type. |
| withAsterisk | boolean | - | If set, the required asterisk is displayed next to the label. Overrides `required` prop. Does not add required attribute to the input. |
| withCellSpacing | boolean | - | Determines whether controls should be separated |
| withErrorStyles | boolean | - | Determines whether the input should have red border and red text color when the `error` prop is set |
| withNativeLevelSelect | boolean | - | Determines whether level select controls should be rendered as native `<select>` elements |
| withSuccessStyles | boolean | - | Determines whether the input should have green border when the `success` prop is set |
| wrapperProps | WrapperProps | - | Props passed down to the root element |
| yearLabelFormat | string \| ((date: string) => string) | - | dayjs label format to display year label or a function that returns year label based on year value |
| yearsListFormat | string \| ((date: string) => string) | - | `dayjs` format for years list or a function that returns year label based on the date value |
| yearsSelectRange | [number, number] | - | Year range for native level select, tuple of `[startYear, endYear]` |


